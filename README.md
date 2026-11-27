# moodledlp

Downloads your Moodle courses for offline study: course files, assignment briefs with their
deadlines, and the text on the course page. It uses Moodle's official mobile-app web service,
so it works on any Moodle that allows the Moodle app (built and tested on Moodle Zuyd).

## Install

```bash
brew tap milangtoth/tap https://github.com/milangtoth/tap
brew install milangtoth/tap/moodledlp
```

Or with Python 3.9+ (no other dependencies): `pipx install git+https://github.com/milangtoth/moodledlp`

## Set up (once)

```bash
moodledlp moodle.myuni.edu --init
```

This asks three things:

1. **Log in.** It checks how the site logs in and walks you through it (details below).
2. **Download folder.** Enter keeps the suggestion (`moodle_download` in the current folder,
   or the folder you chose before).
3. **Courses.** A numbered list of your courses; current ones (no end date, or ending in the
   future) are preselected. Type numbers or course IDs, `all`, or Enter to keep the selection.

To change which courses are downloaded, e.g. at the start of a new term, run
`moodledlp --select`. It shows the list with your current selection; type the numbers you want.
Run `moodledlp --init` again to change the download folder or log in again; it reuses a
working token unless you ask for a new one.

Logging in:

- **Single sign-on** (Microsoft, Google, SURFconext, ...): it gives you a link (already on your
  clipboard) and tells you how to copy the `Location` header from your browser's developer
  tools. Paste it when asked; the input is hidden. The token is checked with Moodle before
  it's saved.
- **Username and password:** it asks for them and gets the token itself.

The token is saved in `~/.config/moodledlp/config.json` (or under `$XDG_CONFIG_HOME`), readable
by you only, together with the folder and courses. The site becomes the default, so later
commands need no address, token or folder.

Run `--init` again when it says the token is no longer valid (expired, reset, or you were
logged out). `--token` or the `MOODLE_TOKEN` variable override the saved token.

The token works like a password. Don't share it or paste it into chats. If it leaks, reset it
on your Moodle at `/user/managetoken.php` (**Reset** next to "Moodle mobile web service"), then
run `--init` again. To forget it on this computer, delete the config file.

## Everyday use

```bash
moodledlp --dry-run         # what is new/changed in your courses? downloads nothing
moodledlp                   # download/update your selected courses
moodledlp --list            # all your courses, marked [selected] / [downloaded]
moodledlp --select          # change which courses are downloaded
moodledlp --course ID       # just this course, this time
```

If Moodle has a new course you haven't selected, the run says so; add it with `--select`.

| Flag        | Meaning                                                              |
|-------------|----------------------------------------------------------------------|
| `--init`    | Log in, pick the download folder and courses, and save them          |
| `--select`  | Change which courses are downloaded                                  |
| `--course`  | Only this course ID this time (repeat for several)                   |
| `--all`     | Every course you're enrolled in, this time                           |
| `--refresh` | Only courses that already have a folder in the download folder       |
| `--dry-run` | Show new/updated files without downloading                           |
| `--list`    | List your courses and exit                                           |
| `--out`     | Download folder for this run (default: the one saved by `--init`)    |
| `--delay`   | Seconds between downloads (default 0.2)                              |
| `--token`   | Use this token instead of the saved one                              |
| `--version` | Show the version                                                     |

## What you get

Files land in `<download folder>/<course>/<NN section>/...`, mirroring the course page:

- Moodle subsections (for example Week 1 > Lecture) are nested, as in `04 Week 1/Lecture/...`.
- Folders and books get their own folder (a book's chapters go in
  `<Book name>/<chapter>/index.html`).
- Once a section has a folder it keeps it, so a section inserted later doesn't renumber the
  others (the new one may share a number, like `00 General` and `00 Intro`).
- `links.md` in each course folder lists the course's links to other websites.

Each course also gets text from the course page:

- `about.md` in a section folder: the section intro, text blocks and activity descriptions.
  Moodle files linked from that text (PDFs, images) are downloaded to `files/` next to it and
  linked locally. Links to other websites also go into `links.md`.
- `<assignment>/assignment.md` for each assignment: open, due and cut-off dates, the brief,
  and its attached files in the same folder.
- `deadlines.md` in the course folder: all assignments, upcoming first. Each run also prints
  what's due in the next 14 days.

Files linked from course text come without a date from Moodle, so they're downloaded once and
not checked for updates afterwards.

Two hidden files in each course folder keep track of things: `.moodle_course_id` (which course
this folder is, so you can rename the folder) and `.moodle_manifest.json` (what was downloaded,
and which folder each section uses).

## Your files are safe

- A file is only re-downloaded when Moodle's copy changed since the last download.
- If you edited your copy (notes in a PDF, work in a notebook) and Moodle's copy changed too,
  yours is kept and Moodle's new version is saved next to it as `<name>.moodle-new.<ext>`.
  Merge what you need, then delete the `.moodle-new` file. The same goes for `about.md`,
  `assignment.md` and `deadlines.md`.
- Nothing you have is deleted. If Moodle is reorganised, files are downloaded to their new
  place and your old copies stay. Local files that are no longer on Moodle in its current
  layout (old copies, or your own notes) are listed in `stale_or_local_only.txt` in the course
  folder, so you can clean up yourself. Only `links.md` and `stale_or_local_only.txt` are
  removed when they would be empty.
- Only course folders directly inside the download folder are updated. Courses you move into
  a subfolder such as `Archive/` are left alone.

## Troubleshooting

| Message                               | Fix                                                                 |
|---------------------------------------|---------------------------------------------------------------------|
| `invalidtoken` / "token no longer valid" | Run `--init` again                                               |
| `servicenotavailable` / web services disabled | Your Moodle doesn't allow the app; ask its IT desk          |
| `ProxyError` / connection errors      | Check your connection, VPN or proxy                                  |
| Files fail one by one                 | Re-run; finished files are skipped                                   |
| `no courses selected`                 | Run `--select`, or use `--course` / `--all`                          |
| `couldn't read assignments`           | The site doesn't allow it; their files are still downloaded as before |

## Studying with an AI tutor

Give Claude (or another assistant that can read a folder) access to your download folder, keep
a `progress.md` there, and ask it to teach only from these files and cite them.

## License

MIT
