# SkyNet Phase 2.9 — Permission-based proactive desktop intelligence

Proactive assistance is off by default. Enable the profile at
`${XDG_CONFIG_HOME:-$HOME/.config}/skynet/proactive.json` and grant each source its own
permission. A running agent applies changes when you run `skynet proactive reload`.
Remove a rule, set its permission to `false`, or set `enabled` to `false` and reload to
revoke access. The agent clears pending notices and approvals when the profile changes.
An invalid profile disables proactive assistance.

## Setup

Save a user-owned JSON file protected from writes by other users. Use the exact names
of user systemd services you intend to monitor and absolute paths for their logs.

```json
{
  "enabled": true,
  "quiet": false,
  "desktop": false,
  "exclude_apps": ["presentation"],
  "tasks": "suggest",
  "resource_pressure": "suggest",
  "services": {
    "my-dev.service": {
      "permission": "approve",
      "log": "/home/me/project/development.log"
    }
  },
  "apps": {
    "editor": {"error": "suggest", "changed": "observe"}
  },
  "reminders": {
    "review-build": {"at": 1800000000, "permission": "suggest"}
  }
}
```

Use a future Unix timestamp in seconds for each one-shot workflow reminder. A separate
agent instance can select a profile with `skynet serve --proactive-config /absolute/path.json`.

```sh
skynet proactive reload
skynet background system_resources --notify
skynet proactive inbox
skynet proactive inspect NOTICE_ID
skynet proactive dismiss NOTICE_ID
```

An opted-in application adapter can send `skynet proactive event editor error EVENT_ID`
or `skynet proactive event editor changed EVENT_ID`. Use a stable opaque identifier
for retries and a new identifier for a distinct event. The IPC endpoint uses the
agent's same-UID boundary. The configured app name identifies a declared source,
and events from local processes under that UID remain assertions. The event schema
accepts identifier tokens and fixed event kinds.

## Triggers and delivery

| Trigger | Source and confidence gate | Priority |
| --- | --- | --- |
| Development service failure | The exact configured user unit enters or is found in systemd's `failed` state. The worker batches a read-only query every five seconds and latches each failure until the unit returns to an active or inactive state. | High |
| Background completion | The user-enabled `--notify` task reaches successful completion in the supervisor. The callback publishes the task ID only. | Low |
| Repeated application errors | Three distinct events from the same authorized app within 60 seconds. Retries with the same ID are deduplicated. | Normal |
| Memory pressure | Linux reports less than 10% available memory in two consecutive five-second samples. The episode resets at 15%. The suggestion offers to pause builds or close unused tabs after saving. | Normal |
| Workflow reminder | An explicitly entered future deadline arrives while the profile is active. | Low |
| Monitored application change | An explicitly authorized application submits a typed change event. The notice attributes the change to the application. | Low |

Only enabled service and memory sources are sampled. The remaining triggers wake
the worker on task completion, an application event or a scheduled deadline.
Source registration establishes relevance, and the table defines the minimum evidence
for confidence. The worker applies the capability grant, active window and desktop
work checks, priority, quiet mode, exclusions and recent history before choosing delivery.

The passive local inbox is the default. Low and normal priority notices stay there.
An optional desktop alert requires high priority, `desktop: true`, quiet mode off,
no active SkyNet desktop action, and an unfocused Hyprland desktop. A focused or
unknown window state sends the notice to the inbox. Excluded application sources
produce no notices. Quiet mode keeps suggested messages in the inbox. Native alerts
use the local session bus with normal desktop urgency. [systemctl](https://www.freedesktop.org/software/systemd/man/latest/systemctl.html) · [notify-send](https://manpages.debian.org/unstable/libnotify-bin/notify-send.1.en.html)

The service retains at most 48 inbox notices for one hour, admits up to five per
rolling minute, and attempts at most one desktop alert per minute. A five-minute
cooldown applies per source and trigger, with an individual key for each monitored
task or scheduled reminder. A subsequent episode replaces the older notice for
the same key. Dismissal removes the notice and suppresses that key for seven days,
including after a service restart. The state file holds at most 256 scope digests
and expiry times under the agent's local state directory.

## Permissions and privacy

| Permission | Allowed behavior |
| --- | --- |
| `observe` | Evaluate an authorized trigger and increment its observation counter. |
| `suggest` | Add an eligible suggestion to the inbox. Desktop delivery requires a separate opt-in. |
| `approve` | Offer one read-only inspection of the log attached to an eligible service notice. `skynet proactive inspect NOTICE_ID` is the explicit approval for that inspection. |
| `preauthorized` | Run the same read-only inspection automatically for an eligible failure of the exact configured service, using its configured log path. This permission is available only for service logs. |

Inspection opens a user-owned regular file, rejects symlink traversal, reads up to
4 KiB from its end, and reports bytes scanned plus the count of lines starting with
`ERROR`, `FATAL`, or `CRITICAL`. The inbox and IPC carry the summary and fixed
suggestion text. Focus observation is limited to the delivery decision and uses
window presence and class. Screenshots, input history, app text and log bodies
have no role in decisions. The worker has read-only adapters, a local inbox and
optional local notification delivery. It has no desktop input, service restart,
process termination, external messaging or model capability. Emergency stop gates
new observations, desktop delivery and inspection.

## Evaluation

The repeatable demonstration uses the normal CLI and same-UID agent socket with
injected readings for service state, available memory and a focused unrelated
editor. It exercises the production five-second cadence, task supervisor, inbox
and file inspection. A separate run verifies an actual transient user service
that transitions from active to failed, generates a notice and permits one inspection
after approval. The run resets its own temporary unit.
[Fixture evidence](../results/phase2.9/demonstrations.json) ·
[Live systemd evidence](../results/phase2.9/live-systemd.json)

| Metric | Fixture result |
| --- | --- |
| Suggestion precision | 3 of 3 notices matched the labeled scenarios. |
| False-positive rate | 0 of 4 negative episodes. The episodes cover disabled or unregistered input, healthy readings, unmonitored completion and an isolated memory dip. |
| Duplicate notification rate | 0 of 3 notices. The fixture continued reporting the same failure across probe cycles. |
| User interruption frequency | 0 desktop notifications across the three demonstrations. |
| Detection latency | About 5.0 s for a service failure, 14 ms from monitored task submission, and 10.0 s for sustained memory pressure. The live systemd failure reached the inbox in 4.0 s. |
| Additional model invocations | 0. |
| Idle resource consumption | About 15 ms of process CPU in each 10 s idle sample. End-of-window RSS was 66.45 MiB disabled and 66.48 MiB enabled. The enabled sample uses healthy fixtures and excludes subprocess cost. |
| Unauthorized action count | 0. One specifically approved log inspection executed. |

Focused tests also cover repeated events, reminders, observation-only mode,
persistent dismissals, exclusions, rate limits, revocation, preauthorized log
summaries, quiet mode and idle desktop delivery through a fixture publisher.
The labeled sample is small. Live desktop banners, long-duration idle overhead,
short-lived service failures between probes and pressure confined to a memory
cgroup were outside the evaluation.

Reproduce the labeled evaluation from the repository root.

```sh
SKYNET_PHASE29_EVIDENCE=results/phase2.9/demonstrations.json \
  uv run --frozen pytest agent/tests/test_proactive.py -q --tb=short
```
