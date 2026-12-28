# Screenshots to take

They tell one story: a real bug, from the alert to the pull request. They use the
incident of 2026-12-28 that is already on record, so taking them costs no model spend.
Every number below is in [AI_RESULTS.md](ai/AI_RESULTS.md).

## Before you start

- Start the Codespace, open the dashboard, and stop the Codespace when you are done.
- The account's email shows at the bottom left of every dashboard page, and in Slack.
  Crop or cover it, and leave other Slack channels out of the picture.
- On a Mac, Shift-Command-4 lets you drag over the part you want. The picture is saved
  on the desktop.

## The list

| # | Page | What to show | Caption |
|---|---|---|---|
| 1 | **Overview** | The whole page | Sentinel investigates alerts and asks before it changes a live system. |
| 2 | **Incidents**, then **Checkout high error rate**, opened 2026-12-28 20:11 UTC | The top of the page | It found the cause in seven minutes, down to the line of code. |
| 3 | The same page | **Step by step** | A supervisor plans the work, and each specialist looks only at its own area. |
| 4 | The same page | **Why it chose this** | It shows the evidence, and the explanation it ranked lower. |
| 5 | Slack, the incident's thread | The request and your approval | Only an admin's answer counts. |
| 6 | The incident page | **Approval steps** | One approval to test the fix, and another to open the pull request. |
| 7 | GitHub, the pull request | **Files changed** | One line in one file. A person reviews and merges it. |
| 8 | The incident page | **Run record** | Every model call, tool call and dollar is recorded. |
| 9 | **Agent runs** | The list | Runs that ended without a fix are shown too. |
| 10 | **Trends and advice** | **How they ended** | How every incident on the demo cluster ended. |

If you want only four, take 2, 4, 5 and 7.

## Do not say

- "In production", "it fixed the live service" or "it merged the fix". The incident closed
  because the test stopped sending the orders that crashed.
- "It learns and gets better". It recalled a solved incident once, and nothing shows that
  this made it faster or more accurate.
- A success rate. Each fault has run only a few times.

**Run record** shows $1.16 for the investigation and, under **Sentinel's own count**,
$1.41 for the whole run. The bar at the top of the incident page counts only the first
wait for approval, so do not quote its times.

The Slack thread shows only the first of this run's requests. The others did not reach
the thread then. That is fixed. The last message there is a test message; leave it out.
