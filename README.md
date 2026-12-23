# DevContribution

GitHub Developer Contribution Analytics

*Every Commit Counts. Every Contribution Matters.*

## Core features

- Developer-wise commit statistics
- Lines added, deleted and modified
- Individual contribution percentages
- Repository-wide analytics
- Developer activity comparison
- CSV, Excel and PDF reports

## Run

Needs Windows, Python 3.9+ and Git. It runs only as administrator.

- **Window:** double-click `DevContribution.bat`.
- **Administrator terminal:** `py dev_contribution.py owner/repository [--branch NAME] [--include-generated] [--existing-by-developer] [--out FOLDER]`

Reports are saved in `DevContribution_Reports`, beside this folder. The PDF is made with Microsoft Edge or
Google Chrome and is named `{repo}_{date and time}_Report.pdf`. To join people who commit under several
names, edit `aliases.txt`.
