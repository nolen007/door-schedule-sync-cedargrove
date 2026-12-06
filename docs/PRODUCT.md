# Product

## Purpose
Door Schedule Sync keeps UniFi Access door unlock schedules in step with the calendars a
building already uses (Google Calendar, iCal feeds). When a room is booked, its door is set
to unlock for that window; when the booking ends, the hours are taken back out.

**Badges always work.** The app never changes who can badge in. It only edits the unlock
schedules attached to doors. This sentence is in the footer of every page on purpose.

## Users
- **Facilities / office admin** (primary). Non-technical. Sets the app up once, then checks
  in occasionally: "Is the front door going to unlock for tomorrow's 9am meeting?"
- **Whoever hosts an event** (secondary). Needs a one-off unlock (a delivery, a visitor)
  without learning the UniFi console. They use the Ad-hoc page.
- **The IT person who installed it.** Cares about the UniFi token, certificates, HTTPS,
  and that nothing leaks. Lives on the Settings and Calendars pages.

## What a visit looks like
1. Open Dashboard. Scan door list: lock state, next unlock window, last check.
2. Anything wrong is labelled "Needs attention" with a text reason, never colour alone.
3. Fix it (re-check, add a calendar, cancel an ad-hoc window) and leave.

## Principles
- **Calm, not clever.** Reads like a well-made internal tool: flat, quiet, plain words.
- **Status is always words.** Every state has a text label; colour and shape only support it.
- **Say what it did and what it didn't.** Messages are exact ("Calendars read and doors
  checked."). Tests assert these strings, so wording changes are deliberate.
- **One primary action per view.** Destructive actions are plain red text, never a loud button.
- **Safe by default.** Plain HTTP turns sign-in off; destructive actions confirm first.
- **Works on a phone.** Admins check doors from the hallway: 16px text, 44px tap targets,
  tables that stack on narrow screens.

## Not goals
No door control (no lock/unlock buttons), no user or badge management, no theming,
no dashboards-for-dashboards' sake.
