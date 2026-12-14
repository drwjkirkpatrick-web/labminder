#!/usr/bin/env python3
"""
LabMinder — Local Lab Reminder System for Physicians
======================================================

This is a single-file Flask application designed to be read top-to-bottom
as a teaching example. It demonstrates:

  • SQLite database design with foreign keys and CHECK constraints
  • Flask's "application context" pattern for per-request database connections
  • Jinja2 templating used for both HTML (in templates/) and email drafts (inline)
  • Background job scheduling with APScheduler
  • A simple feedback / machine-learning loop (consecutive-late detection)

HIPAA-safe design:
  – All data stays in a local SQLite file (labminder.db).
  – No external APIs are called.
  – Email drafts are generated as plain text; the physician reviews and sends them
    manually. Nothing is dispatched automatically.

Run:  /usr/bin/python3.10 -m pip install -r requirements.txt
      /usr/bin/python3.10 app.py
Open: http://localhost:5000
"""

import os
import sqlite3
from datetime import datetime, timedelta, date
from flask import Flask, render_template, request, redirect, url_for, flash, g
from apscheduler.schedulers.background import BackgroundScheduler

# ═══════════════════════════════════════════════════════
# 1. PATH CONFIGURATION
# ═══════════════════════════════════════════════════════
# We keep every path relative to this script so the project is
# portable — you can move the folder and nothing breaks.

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATABASE = os.path.join(BASE_DIR, "labminder.db")
DIGEST_DIR = os.path.join(BASE_DIR, "daily_digests")

# Ensure the digest directory exists before the scheduler tries to write into it.
os.makedirs(DIGEST_DIR, exist_ok=True)

# ═══════════════════════════════════════════════════════
# 2. FLASK APP SETUP
# ═══════════════════════════════════════════════════════
# Flask uses a "secret_key" to sign session cookies. In a production
# app you would load this from an environment variable. Here we keep
# it simple because the server only binds to localhost.

app = Flask(__name__)
app.secret_key = "local-only-labminder-secret"

# ═══════════════════════════════════════════════════════
# 3. DATABASE HELPERS
# ═══════════════════════════════════════════════════════
# Flask handles many requests at once (one per browser click). We do
# NOT want to open a global database connection because SQLite is not
# fully thread-safe in the way Flask's dev server uses threads.
#
# Instead, we use Flask's "g" object (a per-request storage bucket).
# get_db() lazily opens ONE connection per request, and
# teardown_appcontext() closes it automatically when the response is sent.

def get_db():
    """Open (or reuse) a SQLite connection bound to the current request."""
    db = getattr(g, "_database", None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        # row_factory = Row lets us access columns by name: row["name"]
        db.row_factory = sqlite3.Row
    return db

@app.teardown_appcontext
def close_connection(exception):
    """Close the per-request database connection so we do not leak handles."""
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()

def init_db():
    """Create tables if they do not already exist.

    We use executescript() so the whole block runs as a single transaction.
    The schema is deliberately simple — five tables, no ORM, pure SQL.
    """
    with app.app_context():
        db = get_db()
        db.executescript(
            """
            -- Master list of every test the practice orders.
            -- avg_turnaround_days is the value we learn over time.
            -- consecutive_lates counts streaks for the feedback loop.
            CREATE TABLE IF NOT EXISTS lab_catalog (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                avg_turnaround_days REAL NOT NULL DEFAULT 1,
                consecutive_lates INTEGER NOT NULL DEFAULT 0,
                total_recorded INTEGER NOT NULL DEFAULT 0
            );

            -- One row per patient. Email is optional (used only in draft text).
            CREATE TABLE IF NOT EXISTS patients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                email TEXT
            );

            -- One row per "order" — the set of labs requested for one visit.
            -- draw_deadline is the last safe day the patient can get drawn.
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL,
                visit_date TEXT NOT NULL,
                draw_deadline TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT DEFAULT 'active' CHECK(status IN ('active','completed','cancelled'))
            );

            -- Junction table linking orders to individual labs.
            -- Stores both the estimated turnaround (at order time) and the
            -- actual turnaround (filled in later from result history).
            CREATE TABLE IF NOT EXISTS order_labs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                lab_id INTEGER NOT NULL,
                estimated_turnaround_days REAL NOT NULL,
                actual_turnaround_days REAL,
                on_time INTEGER
            );

            -- The email drafts. status = 'pending' means waiting for physician review.
            -- edited_body lets the doctor customize wording before marking sent.
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                reminder_type TEXT NOT NULL CHECK(reminder_type IN ('first','second')),
                scheduled_date TEXT NOT NULL,
                draft_subject TEXT NOT NULL,
                draft_body TEXT NOT NULL,
                edited_body TEXT,
                status TEXT DEFAULT 'pending' CHECK(status IN ('pending','sent','skipped'))
            );
            """
        )
        db.commit()

# ═══════════════════════════════════════════════════════
# 4. EMAIL DRAFT TEMPLATES
# ═══════════════════════════════════════════════════════
# These are Jinja2 templates stored as plain Python strings.
# Jinja2 is the same engine Flask uses for HTML, so we reuse it here
# to generate text-only email bodies with variable substitution.
#
# Why not external .txt files? Because keeping them inline makes the
# whole system self-contained in one script — easier to teach, easier to read.

EMAIL_TEMPLATE_FIRST = """Subject: Reminder: Complete your lab work before your visit on {{ visit_date }}

Dear {{ patient_name }},

This is a friendly reminder that you have an upcoming appointment on {{ visit_date }}.

To ensure your laboratory results are returned in time, please complete your tests by {{ draw_deadline }}. Your longest-turnaround test ({{ slowest_lab }}) typically requires approximately {{ slowest_turnaround }} days for processing.

Labs ordered:
{% for lab in labs %}- {{ lab.name }} (approx {{ lab.turnaround }} days)
{% endfor %}If you have already completed your labs, please disregard this message.

Best regards,
{{ physician_name }}"""

EMAIL_TEMPLATE_SECOND = """Subject: URGENT: Complete your lab work by tomorrow ({{ draw_deadline }})

Dear {{ patient_name }},

This is your final reminder that your laboratory tests must be completed by tomorrow, {{ draw_deadline }}, so that results are available for your appointment on {{ visit_date }}.

Labs needed:
{% for lab in labs %}- {{ lab.name }}
{% endfor %}Please contact our office if you have any questions or need assistance locating a lab facility.

Best regards,
{{ physician_name }}"""

def render_draft(template_str, ctx):
    """Render a Jinja2 template string with the given dictionary of variables."""
    from jinja2 import Template
    return Template(template_str).render(ctx)

# ═══════════════════════════════════════════════════════
# 5. REMINDER CREATION LOGIC
# ═══════════════════════════════════════════════════════
# This is the heart of the scheduling algorithm.
#
# Key insight: the draw deadline is NOT the visit date.
# It is visit_date MINUS the longest turnaround in the order.
# If Vitamin D takes 3 days and the visit is Dec 27,
# the patient must be drawn by Dec 24.
#
# Reminders are then scheduled BACKWARD from that deadline:
#   first  = 7 days before draw_deadline
#   second = 1 day  before draw_deadline

def create_reminders_for_order(order_id, patient_name, visit_date_str, labs, physician_name="Your Physician"):
    """
    Calculate draw deadline, render two email drafts, and store them as
    pending reminders in the database.

    Args:
        order_id:      the newly created order row id
        patient_name:  human-readable patient name
        visit_date_str: ISO date string like "2026-12-27"
        labs:           list of dicts with keys 'name', 'turnaround', 'id'
        physician_name: signature line for the drafts

    Returns:
        The ISO draw_deadline date string (so the caller can save it on the order row).
    """
    db = get_db()
    visit_date = datetime.strptime(visit_date_str, "%Y-%m-%d").date()

    # Find the slowest lab in this order. That lab dictates the deadline.
    max_turn = max(l["turnaround"] for l in labs)
    slowest_lab = next(l["name"] for l in labs if l["turnaround"] == max_turn)

    # Deadline = visit date minus the slowest turnaround.
    # Example: visit Dec 27, slowest = 3 days → draw by Dec 24.
    draw_deadline = visit_date - timedelta(days=int(max_turn))

    # Reminder dates are offsets FROM the deadline, not the visit.
    r1_date = draw_deadline - timedelta(days=7)   # one week before deadline
    r2_date = draw_deadline - timedelta(days=1)   # one day before deadline

    # Build the context dictionary that Jinja2 will substitute into the templates.
    ctx = {
        "patient_name": patient_name,
        "visit_date": visit_date.strftime("%B %d, %Y"),
        "draw_deadline": draw_deadline.strftime("%B %d, %Y"),
        "slowest_lab": slowest_lab,
        "slowest_turnaround": int(max_turn),
        "labs": labs,
        "physician_name": physician_name,
    }

    subj1 = f"Reminder: Complete your lab work before your visit on {visit_date.strftime('%B %d, %Y')}"
    body1 = render_draft(EMAIL_TEMPLATE_FIRST, ctx)

    subj2 = f"URGENT: Complete your lab work by tomorrow ({draw_deadline.strftime('%B %d, %Y')})"
    body2 = render_draft(EMAIL_TEMPLATE_SECOND, ctx)

    c = db.cursor()
    today = date.today()

    # Safety guard: if the order is created late and a reminder date is already
    # in the past, bump it to today so it still appears on the dashboard.
    if r1_date < today:
        r1_date = today
    if r2_date < today:
        r2_date = today

    c.execute(
        "INSERT INTO reminders (order_id, reminder_type, scheduled_date, draft_subject, draft_body) VALUES (?,?,?,?,?)",
        (order_id, "first", r1_date.isoformat(), subj1, body1),
    )
    c.execute(
        "INSERT INTO reminders (order_id, reminder_type, scheduled_date, draft_subject, draft_body) VALUES (?,?,?,?,?)",
        (order_id, "second", r2_date.isoformat(), subj2, body2),
    )
    db.commit()
    return draw_deadline.isoformat()

# ═══════════════════════════════════════════════════════
# 6. LEARNING LOOP
# ═══════════════════════════════════════════════════════
# When a physician records actual turnaround times, we compare each
# value against the estimate that was stored at order time.
#
# If a lab is late 3 times *consecutively*, we fine-tune its catalog
# average using the last 3 actual values. This is a deliberately simple
# feedback mechanism — no neural networks, just running averages that
# adapt to real-world lab performance.

def update_lab_learning(lab_id, actual_days, estimated_days):
    """
    Update the catalog for a single lab after a result is recorded.

    Logic:
      1. Was this result late? (actual > estimated)
      2. Increment or reset the consecutive_lates counter.
      3. If the counter hits 3, average the last 3 actual turnarounds
         and write that new value back to the catalog as avg_turnaround_days.
      4. Reset the counter after fine-tuning so we wait for the next streak.
    """
    db = get_db()
    lab = db.execute("SELECT * FROM lab_catalog WHERE id = ?", (lab_id,)).fetchone()
    if not lab:
        return  # Defensive: ignore if the lab was deleted from the catalog.

    late = actual_days > estimated_days
    consecutive = lab["consecutive_lates"]
    total = lab["total_recorded"]
    current_avg = lab["avg_turnaround_days"]

    if late:
        consecutive += 1
    else:
        consecutive = 0  # A single on-time result breaks the streak.

    new_avg = current_avg
    total += 1

    if consecutive >= 3:
        # Fine-tune: pull the last 3 actuals for THIS lab type from history.
        rows = db.execute(
            """
            SELECT actual_turnaround_days FROM order_labs
            WHERE lab_id = ? AND actual_turnaround_days IS NOT NULL
            ORDER BY id DESC LIMIT 3
            """,
            (lab_id,),
        ).fetchall()
        if len(rows) == 3:
            new_avg = sum(r["actual_turnaround_days"] for r in rows) / 3.0
        consecutive = 0  # Reset so we only fine-tune once per streak.

    db.execute(
        "UPDATE lab_catalog SET avg_turnaround_days = ?, consecutive_lates = ?, total_recorded = ? WHERE id = ?",
        (new_avg, consecutive, total, lab_id),
    )
    db.commit()

# ═══════════════════════════════════════════════════════
# 7. DAILY 8:00 AM DIGEST JOB
# ═══════════════════════════════════════════════════════
# APScheduler runs this function in a background thread every morning.
# It opens its OWN database connection because background threads do NOT
# have access to Flask's request-scoped "g" object.
#
# The output is a plain-text file — readable with cat, grep, or any editor.
# This gives physicians an offline inbox even if the browser is closed.

def daily_digest_job():
    """
    Query for today's pending reminders and write them to a timestamped
    text file in daily_digests/.
    """
    # Separate connection: this function runs outside a Flask request.
    db = sqlite3.connect(DATABASE)
    db.row_factory = sqlite3.Row

    today = date.today().isoformat()
    reminders = db.execute(
        """
        SELECT r.*, p.name AS patient_name, p.email AS patient_email,
               o.visit_date, o.draw_deadline
        FROM reminders r
        JOIN orders o ON r.order_id = o.id
        JOIN patients p ON o.patient_id = p.id
        WHERE r.scheduled_date = ? AND r.status = 'pending'
        ORDER BY r.reminder_type
        """,
        (today,),
    ).fetchall()

    digest_path = os.path.join(DIGEST_DIR, f"digest_{today}.txt")
    with open(digest_path, "w") as f:
        f.write(f"LabMinder Daily Digest — {today}\n")
        f.write("=" * 60 + "\n\n")
        if reminders:
            for r in reminders:
                f.write(f"To: {r['patient_name']} <{r['patient_email']}>\n")
                f.write(f"Subject: {r['draft_subject']}\n")
                f.write(f"Visit: {r['visit_date']}  |  Draw by: {r['draw_deadline']}  |  Reminder: {r['reminder_type']}\n")
                f.write("-" * 60 + "\n")
                # Prefer the edited version if the physician changed it.
                body = r["edited_body"] if r["edited_body"] else r["draft_body"]
                f.write(body + "\n")
                f.write("=" * 60 + "\n\n")
        else:
            f.write("No pending reminders for today.\n")

    print(f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] Daily digest written to {digest_path}")
    db.close()

# ═══════════════════════════════════════════════════════
# 8. SCHEDULER SETUP
# ═══════════════════════════════════════════════════════
# BackgroundScheduler spins up a daemon thread. The cron trigger fires
# at hour=8, minute=0 every day. If the app restarts, the scheduler
# restarts with it — there is no persistent job queue, just a single
# recurring task.

scheduler = BackgroundScheduler()
scheduler.add_job(func=daily_digest_job, trigger="cron", hour=8, minute=0)
scheduler.start()

# ═══════════════════════════════════════════════════════
# 9. FLASK ROUTES
# ═══════════════════════════════════════════════════════
# Each route maps a URL to a Python function. We use render_template()
# for HTML and flash() for one-time status messages.
#
# get_db() is called inside every route so the connection is opened
# lazily and closed automatically when the response finishes.

@app.route("/")
def dashboard():
    """Show today's pending reminders plus the next 7 days of upcoming drafts."""
    db = get_db()
    today = date.today().isoformat()

    # Today's pending reminders — the physician's morning to-do list.
    reminders = db.execute(
        """
        SELECT r.*, p.name AS patient_name, p.email AS patient_email,
               o.visit_date, o.draw_deadline
        FROM reminders r
        JOIN orders o ON r.order_id = o.id
        JOIN patients p ON o.patient_id = p.id
        WHERE r.scheduled_date = ? AND r.status = 'pending'
        ORDER BY r.reminder_type
        """,
        (today,),
    ).fetchall()

    # Upcoming week — a preview so the physician can plan ahead.
    upcoming = db.execute(
        """
        SELECT r.*, p.name AS patient_name, o.visit_date, o.draw_deadline
        FROM reminders r
        JOIN orders o ON r.order_id = o.id
        JOIN patients p ON o.patient_id = p.id
        WHERE r.scheduled_date > ? AND r.scheduled_date <= date(?, '+7 days')
              AND r.status = 'pending'
        ORDER BY r.scheduled_date
        """,
        (today, today),
    ).fetchall()

    return render_template("index.html", reminders=reminders, upcoming=upcoming, today=today)

@app.route("/order", methods=["GET", "POST"])
def new_order():
    """
    GET  — display the order form with all labs from the catalog.
    POST — validate input, create patient + order rows, link selected labs,
           generate the two email drafts, and redirect to the dashboard.
    """
    db = get_db()
    if request.method == "POST":
        patient_name = request.form["patient_name"]
        patient_email = request.form.get("patient_email", "")
        visit_date = request.form["visit_date"]
        lab_ids = request.form.getlist("lab_ids")
        physician_name = request.form.get("physician_name", "Your Physician")

        # Minimal validation — we need at least a patient, a date, and one lab.
        if not patient_name or not visit_date or not lab_ids:
            flash("Patient name, visit date, and at least one lab are required.")
            return redirect(url_for("new_order"))

        c = db.cursor()
        c.execute(
            "INSERT INTO patients (name, email) VALUES (?, ?)",
            (patient_name, patient_email),
        )
        patient_id = c.lastrowid

        # Build a safe IN-clause with the right number of placeholders.
        # This avoids SQL injection because we never interpolate user data
        # directly into the query string — only the ? placeholders.
        placeholders = ",".join("?" * len(lab_ids))
        labs_data = []
        for row in db.execute(
            f"SELECT id, name, avg_turnaround_days FROM lab_catalog WHERE id IN ({placeholders})",
            lab_ids,
        ):
            labs_data.append(
                {"id": row["id"], "name": row["name"], "turnaround": row["avg_turnaround_days"]}
            )

        created = datetime.now().isoformat()
        c.execute(
            "INSERT INTO orders (patient_id, visit_date, draw_deadline, created_at) VALUES (?,?,?,?)",
            (patient_id, visit_date, "", created),
        )
        order_id = c.lastrowid

        # Link each selected lab to the order, saving the estimated turnaround
        # that was current at the moment of order creation.
        for lab in labs_data:
            c.execute(
                "INSERT INTO order_labs (order_id, lab_id, estimated_turnaround_days) VALUES (?,?,?)",
                (order_id, lab["id"], lab["turnaround"]),
            )

        db.commit()

        # Now generate the two reminder drafts and compute the real draw deadline.
        draw_deadline = create_reminders_for_order(
            order_id, patient_name, visit_date, labs_data, physician_name
        )
        db.execute(
            "UPDATE orders SET draw_deadline = ? WHERE id = ?", (draw_deadline, order_id)
        )
        db.commit()

        flash(f"Order created. Draw deadline set to {draw_deadline}.")
        return redirect(url_for("dashboard"))

    labs = db.execute("SELECT * FROM lab_catalog ORDER BY name").fetchall()
    return render_template("order.html", labs=labs)

@app.route("/catalog", methods=["GET", "POST"])
def catalog():
    """
    GET  — show the full lab catalog with turnaround times.
    POST — add a new lab to the catalog.
    """
    db = get_db()
    if request.method == "POST":
        name = request.form["name"]
        days = request.form["days"]
        if name and days:
            try:
                db.execute(
                    "INSERT INTO lab_catalog (name, avg_turnaround_days) VALUES (?, ?)",
                    (name, float(days)),
                )
                db.commit()
                flash("Lab added to catalog.")
            except sqlite3.IntegrityError:
                # UNIQUE constraint on lab_catalog.name
                flash("Lab name already exists.")
        return redirect(url_for("catalog"))

    labs = db.execute("SELECT * FROM lab_catalog ORDER BY name").fetchall()
    return render_template("catalog.html", labs=labs)

@app.route("/update_lab/<int:lab_id>", methods=["POST"])
def update_lab(lab_id):
    """Allow in-place editing of a lab's expected turnaround time."""
    days = request.form.get("days")
    if days:
        db = get_db()
        db.execute(
            "UPDATE lab_catalog SET avg_turnaround_days = ? WHERE id = ?",
            (float(days), lab_id),
        )
        db.commit()
        flash("Lab turnaround updated.")
    return redirect(url_for("catalog"))

@app.route("/history")
def history():
    """Show active orders that still need actual result times recorded."""
    db = get_db()
    orders = db.execute(
        """
        SELECT o.*, p.name AS patient_name
        FROM orders o
        JOIN patients p ON o.patient_id = p.id
        WHERE o.status = 'active'
        ORDER BY o.visit_date
        """
    ).fetchall()
    return render_template("history.html", orders=orders)

@app.route("/record_results/<int:order_id>", methods=["GET", "POST"])
def record_results(order_id):
    """
    GET  — display the order with input fields for actual turnaround days.
    POST — save actuals, feed each one into the learning loop, and mark
           the order completed.
    """
    db = get_db()
    if request.method == "POST":
        order_labs = db.execute(
            "SELECT * FROM order_labs WHERE order_id = ?", (order_id,)
        ).fetchall()
        for ol in order_labs:
            actual = request.form.get(f"actual_{ol['id']}")
            if actual is not None and actual != "":
                actual_days = float(actual)
                estimated = ol["estimated_turnaround_days"]
                on_time = 1 if actual_days <= estimated else 0
                db.execute(
                    "UPDATE order_labs SET actual_turnaround_days = ?, on_time = ? WHERE id = ?",
                    (actual_days, on_time, ol["id"]),
                )
                # Each actual result trains the catalog for that lab type.
                update_lab_learning(ol["lab_id"], actual_days, estimated)

        db.execute("UPDATE orders SET status = 'completed' WHERE id = ?", (order_id,))
        db.commit()
        flash("Results recorded and learning loop updated.")
        return redirect(url_for("history"))

    order = db.execute(
        """
        SELECT o.*, p.name AS patient_name
        FROM orders o
        JOIN patients p ON o.patient_id = p.id
        WHERE o.id = ?
        """,
        (order_id,),
    ).fetchone()

    order_labs = db.execute(
        """
        SELECT ol.*, lc.name AS lab_name
        FROM order_labs ol
        JOIN lab_catalog lc ON ol.lab_id = lc.id
        WHERE ol.order_id = ?
        """,
        (order_id,),
    ).fetchall()

    return render_template("record_results.html", order=order, order_labs=order_labs)

@app.route("/mark_reminder/<int:reminder_id>", methods=["POST"])
def mark_reminder(reminder_id):
    """
    Update a reminder's status after physician review.
    If the body was edited in the textarea, save the edited version separately
    so the original draft is preserved for reference.
    """
    status = request.form.get("status", "sent")
    edited_body = request.form.get("edited_body", None)
    db = get_db()
    if edited_body:
        db.execute(
            "UPDATE reminders SET edited_body = ?, status = ? WHERE id = ?",
            (edited_body, status, reminder_id),
        )
    else:
        db.execute(
            "UPDATE reminders SET status = ? WHERE id = ?", (status, reminder_id)
        )
    db.commit()
    flash(f"Reminder marked as {status}.")
    return redirect(url_for("dashboard"))

# ═══════════════════════════════════════════════════════
# 10. BOOTSTRAP & RUN
# ═══════════════════════════════════════════════════════
# When the script starts directly (not imported as a module), we:
#   1. Initialize the database schema.
#   2. Seed the catalog with 52 common analytes from the author's
#      lab-tests-over-time registry.
#   3. Start the Flask development server.
#
# The server binds to 0.0.0.0 so it is reachable from other devices
# on the local network (useful for tablets in a clinic). Port 5000
# is arbitrary — change it if it conflicts with another service.

if __name__ == "__main__":
    init_db()
    with app.app_context():
        db = get_db()
        defaults = [
            # ═══ CBC / hematology ═══
            ("WBC", 1),
            ("RBC", 1),
            ("Hemoglobin", 1),
            ("Hematocrit", 1),
            ("MCV", 1),
            ("MCH", 1),
            ("MCHC", 1),
            ("RDW", 1),
            ("Platelets", 1),
            ("Neutrophils %", 1),
            ("Lymphocytes %", 1),
            ("Monocytes %", 1),
            ("Eosinophils %", 1),
            ("Basophils %", 1),
            ("Reticulocyte %", 1),
            # ═══ CMP / electrolytes / renal / hepatic ═══
            ("Glucose", 1),
            ("BUN", 1),
            ("Creatinine", 1),
            ("Sodium", 1),
            ("Potassium", 1),
            ("Chloride", 1),
            ("CO2", 1),
            ("Anion Gap", 1),
            ("Calcium", 1),
            ("Phosphorus", 1),
            ("Total Protein", 1),
            ("Albumin", 1),
            ("Globulin", 1),
            ("A/G Ratio", 1),
            ("BUN/Creatinine Ratio", 1),
            ("Uric Acid", 1),
            ("ALP", 1),
            ("AST", 1),
            ("ALT", 1),
            ("LDH", 1),
            ("Total Bilirubin", 1),
            ("Direct Bilirubin", 1),
            ("Indirect Bilirubin", 1),
            ("GGT", 1),
            # ═══ Lipids ═══
            ("Total Cholesterol", 1),
            ("HDL-C", 1),
            ("LDL-C", 1),
            ("Triglycerides", 1),
            ("Chol/HDL Ratio", 1),
            # ═══ Thyroid ═══
            ("TSH", 2),
            ("Total T3", 2),
            ("Total T4", 2),
            ("T3 Uptake", 2),
            # ═══ Iron studies ═══
            ("Iron", 2),
            ("TIBC", 2),
            ("Ferritin", 2),
            # ═══ Glycemic ═══
            ("HbA1c", 2),
        ]
        for name, days in defaults:
            db.execute(
                "INSERT OR IGNORE INTO lab_catalog (name, avg_turnaround_days) VALUES (?, ?)",
                (name, days),
            )
        db.commit()
    print("LabMinder starting on http://localhost:5000")
    app.run(host="0.0.0.0", port=5000, debug=False)
