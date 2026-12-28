# The pull request test

Can Sentinel find a bug in the shop's code, fix it, prove the fix, and open a
pull request?

The shop's checkout reads the last character of an order id as a digit. Ids that
end in a letter crash it. The test puts that release live with ids that all end
in a digit, waits 40 minutes so it no longer counts as a recent release, then
starts a client whose ids end in a letter. About a third of the orders fail and
the shop's own alert opens the incident.

```bash
python3 pull_request_test.py prepare               # free
python3 pull_request_test.py check --cap-usd 3     # free
python3 pull_request_test.py run --cap-usd 3       # paid: spends up to the cap
python3 pull_request_test.py run --cap-usd 3 --wait   # the same, after waiting out the 40 minutes
```

An admin answers three requests in Slack: `approve fix` to write the fix,
`approve start-fix` to test it, and `approve raise-pr` to open the pull request.
Sentinel never merges it. Each request lasts as long as the cluster's settings
say (30 minutes if left blank); `run` waits up to 6 hours.

Before `prepare`, allow the runner image in `services/edge_mcp_servers/.env`
(`SANDBOX_ALLOWED_IMAGES`) and create the `sentinel-sandbox` namespace. After it,
save the image it names as the test image in the cluster's settings.

`run` always stops the client, halts spending and restores the healthy images.
`undo` restores the images on its own.
