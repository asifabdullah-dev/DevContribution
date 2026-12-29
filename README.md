# DevContribution

GitHub Developer Contribution Analytics

*Every Commit Counts. Every Contribution Matters.*

![Report with total commits, lines and each developer's share](screenshots/report.png)

*Top of the report for the public repository [pallets/itsdangerous](https://github.com/pallets/itsdangerous).*

![Table with codebase commits, merge commits, total commits and lines of each developer](screenshots/developers.png)

*Codebase, merge and total commits of each developer (first rows of the table).*

## Core features

- Codebase commits, merge commits and total commits for each developer
- Lines added, deleted and modified
- Individual contribution percentages
- Repository-wide analytics
- Developer activity comparison
- CSV, Excel and PDF reports
- Password-protected web page of a report (AES-256, opened in the browser), uploaded to GitHub Pages
- Saved passwords: look up the password of an earlier upload, or check whether a password opens the online page. They
  stay on your computer, encrypted for your Windows account

## The app

![DevContribution window](screenshots/window.png)

## Run

Needs Windows, Python 3.9+ and Git. It runs only as administrator.

- **Window:** double-click `DevContribution.bat`.
- **Administrator terminal:** `py dev_contribution.py owner/repository [--branch NAME] [--include-generated] [--existing-by-developer] [--protect] [--out FOLDER]`

Reports are saved in `DevContribution_Reports`, beside this folder. The PDF is made with Microsoft Edge or
Google Chrome and is named `{repo}_{date and time}_Report.pdf`. To join people who commit under several
names, edit `aliases.txt`.
