import assert from "node:assert/strict"
import { test } from "node:test"
import { SLACK_APP_LINK, slackVerdict, type SlackStatus } from "./slack.ts"

const base: SlackStatus = {
  connected: true,
  listening: true,
  has_app_token: true,
  team_id: "T1",
  channel: "#incidents",
  admins: [{ email: "a@example.com", in_slack: true }],
}

test("connected means a fix can really be approved", () => {
  assert.deepEqual(slackVerdict(base), { tone: "ok", label: "Connected", problem: null })
  assert.equal(slackVerdict({ ...base, connected: false }).label, "Not connected")
  assert.equal(slackVerdict({ ...base, has_app_token: false, listening: false }).label, "Posts only")
  assert.equal(slackVerdict({ ...base, listening: false }).label, "Not listening")
})

test("an admin without a Slack account cannot approve", () => {
  const v = slackVerdict({ ...base, admins: [{ email: "a@example.com", in_slack: false }] })
  assert.equal(v.label, "Nobody can approve")
  assert.equal(slackVerdict({ ...base, admins: [{ email: "a@example.com", in_slack: null }] }).tone, "ok")
})

test("the app link asks for what the bot needs", () => {
  const url = new URL(SLACK_APP_LINK)
  const manifest = JSON.parse(url.searchParams.get("manifest_json") ?? "")
  assert.equal(manifest.settings.socket_mode_enabled, true)
  for (const scope of ["chat:write", "users:read", "users:read.email", "app_mentions:read", "channels:history"])
    assert.ok(manifest.oauth_config.scopes.bot.includes(scope), scope)
  assert.ok(manifest.settings.event_subscriptions.bot_events.includes("message.channels"))
})
