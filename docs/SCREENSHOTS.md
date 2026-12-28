# Demo video script (about 2 minutes 40 seconds)

The video tells one story: a real bug, from the alert to the pull request. It uses the
incident of 2026-12-28 that is already on record, so recording costs no model spend.
Every number below is in [AI_RESULTS.md](ai/AI_RESULTS.md).

## Before you record

1. Start the Codespace and open the dashboard. Stop the Codespace when you are done.
2. Open these four tabs, in this order:
   - the dashboard's **Overview** page;
   - the resolved incident **Checkout high error rate**, opened 2026-12-28 20:11 UTC;
   - its thread in Slack, scrolled to the alert;
   - the shop's pull request 3 on GitHub, on **Files changed**.
3. Hide bookmarks, notifications and other Slack channels. Set the browser zoom to 125%.
4. On a Mac, press Shift-Command-5 and choose **Record Selected Portion**. Under
   **Options**, pick your microphone.

Read one scene at a time and pause between scenes. Mistakes are easier to cut that way.

## The script

| Time | Show | Say |
|---|---|---|
| 0:00 | **Overview**, still | "This is Sentinel, an AI agent I built for on-call engineers. When an alert fires, it finds the cause and proposes a fix. It changes nothing on the live system until a person says yes." |
| 0:15 | The incident page, top | "Here is a real run on my demo shop, on Kubernetes. I released a version with a bug in it, and more than a third of checkouts started failing. The alert came in, and Sentinel started by itself." |
| 0:33 | Scroll to **The investigation, step by step** | "A supervisor agent plans the work. It asks specialists for metrics, logs, Kubernetes and code changes. Each one looks only at its own area, and the supervisor puts the answers together." |
| 0:52 | Scroll to **Why it chose this** | "In seven minutes it had the cause. Checkout expected every order id to end in a digit. Some end in a letter, and those orders crashed. It names the exact line of code. It also shows the other explanation it considered, and why it ranked that lower." |
| 1:12 | The Slack thread: the request, then your reply | "Then it stops and asks me in Slack. Only an admin's answer counts. I approve, and it writes the fix." |
| 1:27 | Back on the incident page, **Approval steps** | "Next it tests the fix in an isolated container. The same check has to fail on the old code and pass on the new code. It did, so Sentinel asked once more before opening a pull request." |
| 1:45 | GitHub, **Files changed** | "And this is the pull request. One line, in one file. Sentinel does not merge it. A person reviews it, like any other change." |
| 2:00 | Incident page, **Run record** | "Every step is recorded: what it read, what it decided, who approved, and what it cost. The investigation cost a dollar sixteen. With the code fix, the whole run cost a dollar forty-one. It worked on the third attempt." |
| 2:16 | The README, **Results** | "I also injected ten faults. It took the right action in all ten, with no unsafe action, and named the right cause in seven. The failed runs are published too." |
| 2:32 | **Overview** again | "It is tested on a demo cluster, not in production. The code is on GitHub. Thanks for watching." |

## Do not say

- "In production", "it fixed the live service" or "it merged the fix". The incident closed
  because the test stopped sending the orders that crashed.
- "It learns and gets better". It recalled a solved incident once, and nothing shows that
  this made it faster or more accurate.
- A success rate. Each fault has run only a few times.

On screen, **Run record** shows $1.16 for the investigation and, under **Sentinel's own
count**, $1.41 for the whole run. The bar at the top counts only the first wait for
approval, so do not read its times aloud.

If someone asks why Slack shows only the first request: the other two did not reach the
thread in this run. That is fixed.
