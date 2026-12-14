# LabMinder

[![License](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Status](https://img.shields.io/badge/status-active-brightgreen.svg)]()

> A quiet, local-first assistant that watches the calendar so your lab results never miss the appointment.

**LabMinder** is a HIPAA-safe reminder system that lives entirely on your own machine. No cloud APIs, no patient data crossing the wire — just a small Flask application, a SQLite database, and two thoughtful email drafts that wait for your review before they go anywhere.

Physicians enter labs at the point of care. LabMinder calculates the *draw deadline* from the slowest test in the order, then schedules two reminders: one a week before the deadline, and one the day before. Every morning at 8:00 AM it leaves a plain-text digest on disk, ready for review with coffee.

Over time, LabMinder learns. Record how long results actually took, and if a lab is late three times in a row, the system quietly recalibrates its expectations — fine-tuning the catalog so the next patient's deadline is better than the last.

---

## Why this exists

Every physician who orders labs knows the friction:

- The patient shows up for a follow-up, but the results are not back yet.
- The draw was "a few days ago" — not long enough for the slowest test in the panel.
- Rescheduling wastes clinic slots and delays care.

LabMinder solves this with one simple rule: **time the reminder by the slowest lab**, not by habit.

---

## Quick start

```bash
# 1. Clone or enter the project directory
cd ~/projects/labminder

# 2. Install dependencies
/usr/bin/python3.10 -m pip install -r requirements.txt

# 3. Run the application
/usr/bin/python3.10 app.py

# 4. Open your browser
http://localhost:5000
```

The first launch creates `labminder.db` and seeds the catalog with 52 common analytes.

---

## How it works (three screens)

### 1. New Order — day of the appointment

Enter the patient's name, email, and next visit date. Tick the labs you ordered. LabMinder automatically identifies the longest-turnaround test and computes the **draw deadline**.

Two draft reminders are born immediately:

- **First reminder** — sent 7 days before the draw deadline. Friendly, informative, lists every test with its expected turnaround.
- **Second reminder** — sent 1 day before the draw deadline. Urgent, shorter, and focused on action.

Both drafts sit in the database as plain text. They are not emails yet. They are *drafts*, waiting for human eyes.

### 2. Today's Drafts — the physician reviews before sending

Every morning, the dashboard shows only today's pending reminders. Each one appears in an editable text area. Change the wording, add a personal note, fix a date — then mark it **Sent** or **Skip**.

This is the HIPAA safety gate: the machine suggests, the human approves. No automated blast emails. No surprises.

### 3. History — close the loop and teach the system

When results return, open the order in History and enter the *actual* turnaround days for each test. LabMinder compares actual against estimated.

- **On time**? The catalog notes it and keeps the average steady.
- **Late three times in a row**? The system averages those three actual values and updates the catalog's expected turnaround. Future orders automatically use the smarter number.

---

## Daily 8:00 AM digest

Even if you never open the browser, LabMinder writes a plain-text file every morning:

```
daily_digests/digest_YYYY-MM-DD.txt
```

It contains every pending draft for that day — patient names, subjects, and full bodies — formatted like an old-fashioned tickler file. If there is nothing pending, the file simply says so.

---

## Repository structure

```
labminder/
├── app.py                      # Main application — routes, scheduler, learning loop
├── requirements.txt            # Flask + APScheduler
├── README.md                   # You are here
├── LICENSE                     # MIT
├── .gitignore                  # Ignores DB, digests, and cache
├── labminder.db                # SQLite database (created on first run)
├── daily_digests/              # Auto-generated morning digests
└── templates/
    ├── base.html               # Shared layout (nav, flashes, CSS)
    ├── index.html              # Today's drafts + upcoming week
    ├── order.html              # Create a new lab order
    ├── catalog.html            # Manage lab turnaround expectations
    ├── history.html            # Active orders awaiting result entry
    └── record_results.html     # Enter actual turnaround days
```

---

## Data and privacy

- **No network calls.** Every byte stays in `labminder.db` on your local disk.
- **No external APIs.** Turnaround times are entered and learned locally.
- **No automated email dispatch.** The system drafts; the physician sends.
- **SQLite = portable.** Back up the single `.db` file, move it to another machine, or inspect it with any SQLite browser.

---

## Catalog

The default catalog contains 52 analytes mapped from the author's `lab-tests-over-time` registry, covering:

- **CBC / hematology** (WBC, RBC, Hemoglobin, MCV, RDW, differentials, Reticulocyte, etc.) — 1 day
- **CMP / electrolytes / renal / hepatic** (Glucose, BUN, Creatinine, Sodium, Potassium, liver enzymes, bilirubin fractions, GGT, etc.) — 1 day
- **Lipids** (Total Cholesterol, HDL-C, LDL-C, Triglycerides, ratios) — 1 day
- **Thyroid** (TSH, Total T3, Total T4, T3 Uptake) — 2 days
- **Iron studies** (Iron, TIBC, Ferritin) — 2 days
- **Glycemic** (HbA1c) — 2 days

All values are editable in the **Lab Catalog** screen. Add custom tests, adjust expectations, or reset after a lab changes its workflow.

---

## Learning more

This codebase is intentionally small and readable — it is designed as a teaching artifact as much as a tool. Open `app.py` and read the comments section by section: database helpers, Jinja2 draft templates, the draw-deadline math, the background scheduler, and the learning-loop logic.

---

## Contributing

Issues and pull requests welcome at `drwjkirkpatrick-web/labminder`.

If you are a clinician, fork the catalog to match your local lab's actual turnaround times and share what you learn.
