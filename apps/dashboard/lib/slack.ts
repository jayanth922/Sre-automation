// The Slack app Sentinel needs, as a manifest. Opening the link creates it with
// every permission and event already set, which is most of the setup.

const MANIFEST = {
  display_information: { name: "Sentinel", description: "Investigates incidents and asks before it fixes them" },
  features: { bot_user: { display_name: "Sentinel", always_online: true } },
  oauth_config: {
    scopes: {
      bot: ["app_mentions:read", "channels:history", "groups:history", "chat:write", "users:read", "users:read.email"],
    },
  },
  settings: {
    event_subscriptions: { bot_events: ["app_mention", "message.channels", "message.groups"] },
    org_deploy_enabled: false,
    socket_mode_enabled: true,
    token_rotation_enabled: false,
  },
}

export const SLACK_APP_LINK = `https://api.slack.com/apps?new_app=1&manifest_json=${encodeURIComponent(JSON.stringify(MANIFEST))}`

export interface SlackAdmin {
  email: string
  in_slack: boolean | null
}

export interface SlackStatus {
  connected: boolean
  listening: boolean
  has_app_token: boolean
  team_id: string | null
  channel: string | null
  admins: SlackAdmin[]
}

export interface Verdict {
  tone: "ok" | "warn" | "neutral"
  label: string
  /** What is wrong and what to do, or null when approvals work. */
  problem: string | null
}

/** Can a fix actually be approved in Slack right now? */
export function slackVerdict(s: SlackStatus): Verdict {
  if (!s.connected) return { tone: "neutral", label: "Not connected", problem: null }
  if (!s.has_app_token)
    return {
      tone: "warn",
      label: "Posts only",
      problem: "Incidents are posted, but replies are not heard, so no fix can be approved. Add the app token.",
    }
  if (!s.listening)
    return {
      tone: "warn",
      label: "Not listening",
      problem: "Sentinel is not receiving replies right now, so no fix can be approved. If this lasts more than a minute, save the connection again.",
    }
  if (s.admins.some((a) => a.in_slack)) return { tone: "ok", label: "Connected", problem: null }
  if (s.admins.some((a) => a.in_slack === null))
    return { tone: "ok", label: "Connected", problem: "Slack could not say which admins have an account there." }
  return {
    tone: "warn",
    label: "Nobody can approve",
    problem:
      "No admin here has a Slack account with the same email, so nobody can approve a fix. Invite the Slack user's email above and make them an admin.",
  }
}
