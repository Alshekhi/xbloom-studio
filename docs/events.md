# Events the integration fires

Automations can trigger on these. They are the integration's contract with
anything that wants to know how a brew went — the blueprints use them, and so
can your own automations or a service outside Home Assistant.

| Event | When | Payload |
|---|---|---|
| `xbloom_brew_started` | the machine has accepted the brew — every step, including execute | `recipe_name`, `total_pours`, `recipe_water_ml`, `pours` (each pour's running water total `water_ml`, the wait after it `wait_s`, and what it pours: `volume_ml`, `temperature_c`, `pattern`, `flow_rate`), `settings` (`grind`, `water_ml`, `ratio`, `temperature_c` and `flow_rate` when every pour shares them, `first_pour_c`, `dose_g`), `cup_type` |
| `xbloom_brew_completed` | **The brew finished.** Key on this one. | `recipe_id`, `recipe_name`, `dose_g`, `cup_type`, `outcome`, `started_at`, `first_pour_at`, `ended_at`, `duration_s` (first pour to the machine's end signal; empty when either went unheard), and what it was made with: `grind`, `water_ml`, `ratio`, `temperature_c`, `flow_rate` (a value the pours disagree on is omitted rather than guessed), and `first_pour_c` (the first pour's temperature). When the tank's low-water switch read low at the end, also `tank_low: true`, and `water_left_ml` when the switch tripped during this brew. With Coffee Lab on, `focus`: what to notice in this cup, or empty when there is nothing (see [What to notice](#what-to-notice)) |
| `xbloom_brew_failed` | The brew could not start, or the machine gave up on it | `reason`, `recipe_name`, sometimes `step` / `error`; with `reason: no_water`, `water_needed_ml`, the recipe's water |
| `xbloom_brew_stopped` | Someone stopped the brew | `by`, `recipe_name`, `ground` (whether the grinder had run), `dose_g` |
| `xbloom_brew_timeout` | No ending was heard within ten minutes plus the programmed pour times and pauses for tea. Waiting for water does not count, for up to an hour. Also when following the brew ended early, as `reason`: `connect_off`, Connect was turned off during it, or `stop_failed`, Cancel Brew could not reach the machine | `recipe_name`, `reason` when there is one |
| `xbloom_stock_low` | With Coffee Lab on: a kind (coffee, xPod, tea) the home has had fell below the level set for it, in the measure chosen for it | `kind`, `measure`, `level`, `value`, `grams` (coffee and tea) or `pods` (xPods), counting the items whose amount is known, `bags`, `cups`, `days`, `unknown` (items left out because their amount is not known) |
| `xbloom_stock_restored` | The same kind rose back to its level, usually a new bag | the same as `xbloom_stock_low` |
| `xbloom_buy_again` | A finished bag was answered buy again: yes, and no other bag of that coffee is on hand | `bean_id`, `name`, `roaster` |
| `xbloom_bag_opened` | With Coffee Lab on: a bag's status became open through Home Assistant — edited to open, opened by the first brew counted from it, or added already open. Not when an open bag is edited without its status changing, and not for a status changed directly in the Notion database, which Home Assistant learns of only at its next read | `bean_id`, `name`, `kind` |
| `xbloom_todays_cup_picks_changed` | With Coffee Lab on: today's cup was worked out again and the cups it offers are not the same as before — a bag or a recipe was added to them or left them. Not for the first time it is worked out after Home Assistant starts, and not when only their order changed | `cups`: each offered cup as `bag_id`, `bag`, `recipe` (empty for a bag offered without one), best first |
| `xbloom_rating_due` | With Coffee Lab on: a quarter of an hour after the last cup of a sitting, for every brew still waiting for its verdict, whoever started it. The **Ask how the coffee was** blueprint is built on it | `brews`: each question as `brew_id`, `recipe`, `bag`, `changes`, `cups`, `focus` (the sentence of what was to be noticed in it, or empty). Answer one with the `xbloom.rate_brew` action and its `brew_id` |
| `xbloom_machine_brew_started` | A brew started from one of the machine's own recipe slots, which Home Assistant did not send and so cannot follow | |

**Every event of one brew also carries its `run_id`**, the same on each, so a
consumer can tell brews apart and handle a repeated event once. `start_brew`
returns it when asked for a response. Give `start_brew` a `context` — any value
— and every event of that brew carries it back unchanged, so an automation can
route the outcome to whoever started the brew. Events are kept in Home
Assistant's history, and so is a `context` sent with one. A brew started with
a `notify_target` names it on its events too, so an automation can leave to
that caller what the caller is already told. A brew of a tea recipe (brewed
through the tea insert) carries `is_tea: true` on its `xbloom_brew_*` events
other than `xbloom_brew_done_ble`, so what is announced for it can say tea; a
brew from one of the machine's own slots is not known to be one and carries
nothing. Once Home Assistant stops following a brew, a later finish from
the machine carries no remembered recipe name.

With Coffee Lab on, every event of a brew also says what it draws from, as
chosen when it started: `bean_id` and `bean_name` for the bag of coffee,
`xpod_id` for the xPod box and `tea_id` for the tea, each only when one is in
use or named. The recipe's cup type decides which of them the brew is counted
against. `unattributed` is `true` when the brew was asked to count against
nothing.

`by` on a stop is `machine` (stopped on the machine itself), `home_assistant`
(Cancel Brew, or the `stop_brew` action) or `superseded` (a new brew replaced
one still running). A machine that stops over a fault it cannot brew through —
no beans — reports a failure with that reason instead, not a stop.

**`outcome` is the part worth understanding.** The machine's own "your coffee
is ready" (`RD_ENJOY`) is what a completion rests on, but it can fail to be
heard: until xbloom-py 0.3.0 it was dropped whenever the machine packed it into
one Bluetooth notification behind other frames. So:

- **`confirmed`** — `RD_ENJOY` arrived. The machine said so itself.
- **`presumed`** — it did not, but the machine's end-of-pouring frame did, and
  nothing followed within two minutes. The coffee was made; the final signal
  was lost.

Both mean the brew finished, and a consumer should treat them the same unless
it has a reason not to. When neither signal arrives, no completion is fired at
all — that case is genuinely unknown, and becomes `xbloom_brew_timeout` rather
than a completion nobody can stand behind.

`reason` on a failure is a code, not a sentence — `machine_not_found`,
`bluetooth_error`, `recipe_not_found`, `share_link_unreadable`, `not_configured`, `no_beans` — so the
wording belongs to whatever announces it.

**A brew only starts once the machine has accepted every step.** A refused step
is answered with the step's own code, like an accepted one, so the refusal has
to be read out of the reply; when one arrives, or a step gets no reply at all,
the brew stops before the machine is told to execute, and the failure carries
the step as `step`:

- `machine_busy` — the machine is doing something else, or has just been
  powered on: after a power cut it refuses the first command it is sent.
- `not_ready` — the machine is still recovering from a power interruption and
  refuses every command until it is back on its standby screen. Running
  calibration with the right knob gets it there.
- `restore_incomplete` — the same recovery, one step further on.
- `not_on_home_screen` — the machine is not on its standby screen.
- `no_water` — the tank is short of water.
- `recipe_rejected` — the machine did not accept the recipe.
- `command_error` — the machine answered the step with an error code instead of
  its usual reply, and gives no reason.
- `no_reply` — the machine never answered the step, or its replies could not
  be read.

Executing anyway would grind at whatever size the machine last held.

**Low water is a live reading, from a switch.** The machine has no water-level
sensor: one switch reports "water" or "low", and it trips with about 270 ml
still in the tank. It reports the switch only while Home Assistant holds the
Bluetooth link — which it releases when a brew ends. So
`sensor.xbloom_studio_machine_status` drops a water fault at that point, and does
not restore one across a restart, rather than asserting a level nobody is still
reading; a low tank reports itself again on the next connection, and
immediately at the next brew. With the water source on the tap, the switch
still reports the tank, empty or not, so Machine Status ignores it and no
`error_no_water` fires. The other faults are reported once and stay until a
brew starts.

**The last switch reading is kept, with when and where it was made.** Because
`ok` alone cannot tell "water was read" from "nobody is reading", Machine Status
carries `water_low` (true or false), `water_read_at` and `water_read_from` (the
frame it came from: 40521 for the status reply, 40522 for the switch itself).
Every reading of the switch stamps them, on the tap too. They stay when the
status drops a fault, and are not restored across a restart, so no attributes
means no reading since Home Assistant started.

**A brew Home Assistant started follows its tank.** When the switch trips, the
integration counts the water poured since and compares what is left with what
the recipe still needs, and the brew event entity fires `water_low` with the
amounts instead of `error_no_water`. A brew that runs the tank dry pauses until
it is refilled *and* the right knob is pressed: `water_paused`, then `water_refilled`
once water is back. While the switch has tripped, Machine Status carries
`water_left_ml`, `water_needed_ml` and `water_enough_to_finish`. The agent tools
do not treat `no_water` with `water_enough_to_finish: true` as a fault, and
callbacks relay the water events rather than `no_water` itself. In tap mode none of this applies. A brew started at the machine,
whose recipe Home Assistant does not know, still reports `error_no_water`, and
`water_paused` without amounts when it runs dry.

A brew that starts with the water already low reports no `water_low` and no
amounts: the machine only accepts a recipe its own estimate of the water
covers, so the cup will finish, and the completion carries `tank_low: true`
without `water_left_ml`. The same holds after a dry-tank pause topped up with
too little to lift the switch: how much was added is unknown, so the completion
carries `tank_low: true` alone.

**A start refused for water** fires `xbloom_brew_failed` with `reason: no_water`,
whether it came from Home Assistant or from the machine's button. For a recipe
Home Assistant started or prepared it carries `recipe_name` and
`water_needed_ml`; for one it did not, `recipe_name` is null.
A button start answers with no reply, only the water screen, so this one has no
`run_id` or `step`. The water screen of a refused start is not a water pause, and
the low-water report that comes with it is not relayed as `error_no_water`.

Machine Status returns from `no_water` to `ok` only
once the switch has read water for two seconds, so water sloshing during a pour
does not flick it.

**A fault the machine cannot brew through ends the brew.** With no beans in the
hopper it stops the grinder and does nothing further, so waiting for an ending
would leave a brew showing as in progress until it was cancelled by hand: that
fires `xbloom_brew_failed` with the fault as its reason, and `brew_status`
returns to `idle`. A fault it *does* brew through — low water, which the machine
reports mid-pour and carries on — changes nothing; a pause for water stops the
brew's ten-minute limit until the brew resumes, for up to an hour.

**A brew started on the machine itself fires none of these.** It runs no Home
Assistant brew task, so there is nothing to report it; `sensor.xbloom_studio_brew_status`
still follows it to `done`, as long as Home Assistant is holding the Bluetooth
link at the time. Key on the sensor when you want every brew, and on the events
when you want the ones Home Assistant started and everything they carry.

## What to notice

With Coffee Lab on, a brew started from Home Assistant with a bag of coffee is
checked as it starts for anything to notice in the cup, against the last cup of
the same recipe with the same coffee — any bag of it, so a coffee bought again
keeps its history. There is something only when:

| `case` | When |
|---|---|
| `next_change` | The grind, ratio or water temperature is the change asked for after that cup |
| `changed` | The grind, ratio or water temperature differs from that cup |
| `new_bag` | The same recipe and settings, from a new bag of the coffee |
| `first_time` | The recipe has never been brewed with this coffee |

The same recipe with the same coffee at the same settings has nothing to
notice, and neither does a different dose: at one ratio it changes how much is
made, not the cup. Then `focus` is empty, and nothing more is said.

Otherwise `focus` is `{"case", "changes", "text"}`: `changes` lists each
`{"setting", "before", "now"}`, and `text` is one sentence in the brew story's
language — written by the story agent when **Brew Stories** is set to it, and
otherwise a built-in sentence. The **Brew announcements** blueprint says it
with the coffee being ready and can send it to a phone; the brew's callback
carries it; and its rating question shows it again as a reminder.

## Callbacks

A service outside Home Assistant can be told how a brew it started went,
without watching the event stream. Add a callback target in **Settings →
Devices & services → xBloom Studio → Configure → Add a callback target**: a
name, the URL to post to, and either a [Standard Webhooks](https://www.standardwebhooks.com)
secret (`whsec_…`), which signs each message, or the receiver's own key, sent
as `Authorization: Bearer <key>` and only to an `https` URL. Then start the
brew with `notify_target` set to that name.

The target receives that brew's faults, its water warnings that need someone
at the tank (`water`, with `water_event` set to `water_low` when the cup will
not finish, `water_paused` or `water_refilled`, and the amounts), and exactly
one ending — `completed`, `failed`, `stopped` or `timeout` — and, with
`notify_progress`, grinding, each pour, and a pause and its resume (`paused`,
`resumed`; a pause for water is the `water` message instead, and its resume is
still sent). Each is a POST, retried if the receiver is briefly away, of
the form `{"type": "xbloom.brew.<event>", "timestamp", "data": {"event",
"final", "run_id", "recipe", …}, "context"}`, where `data` holds the same facts
as the event and `context` is what `start_brew` was given. A caller names a
target; it can never supply a URL.

With Coffee Lab on, a brew that completed and is worth asking about gets one
more message, later and on its own: `xbloom.rating.due`. Coffee Lab keeps a
question per recipe, bag and version (grind, ratio and the first pour's temperature): cups of the same
one share it, and a different one gets its own, up to three at a time. The
message is sent a quarter of an hour after the caller's last cup — when the
dashboard's card appears too — and covers every question of theirs still
unanswered, so cups brewed close together are asked about once. Its `data` is
`{"event": "rating_due", "final": false, "run_id", "brew_id", "recipe", "bag",
"changes", "brews"}`: `brews` lists each question as `{"brew_id", "recipe",
"bag", "changes", "cups", "focus"}`, and the top-level fields repeat the first. Its
`context` is the brews'. The receiver asks the person how each was and keeps
each answer with the `coffee_lab` tool's `rate_brew` and that `brew_id`; the
answer is kept on every cup of the question and closes its card. Left
unanswered, the card stays.

## Event reference

Most automations only need `sensor.xbloom_studio_brew_status`
(`idle` → `grinding` → `brewing` → `done`) or
`sensor.xbloom_studio_machine_status` (`ok`, `no_water`, `no_beans`,
`dose_water_error`, `gear_position_error`). Brew status stays `done` for 30
minutes, then goes back to `idle`, so trigger on the change to `done` rather
than testing for it later. The rest is here for anything more detailed.

**`event.xbloom_studio_brew_event`** fires the per-stage brew lifecycle. Its *state* is a
timestamp, not the event name, so `to: "brew_done"` never matches — trigger on any state
change and test `trigger.to_state.attributes.event_type`:

| `event_type` | When | Attributes |
|---|---|---|
| `brew_started` | the first pour begins | `recipe_name` |
| `brew_done` | the cup is ready: for a brew Home Assistant started, at its completion; otherwise on the machine's own end signal, or its done screen when that goes unheard | `recipe_name`, `duration_s` (first pour to the end; empty when the first pour went unheard); for a brew Home Assistant started that ended with the water low, `tank_low`, and `water_left_ml` when the switch tripped during it; when its cup has something to notice, `focus` (the sentence); `notify_target` when it was started with one; and `is_tea: true` when it was a tea |
| `grinder_started` | a recipe brew starts, with the grinder or without | |
| `grinder_stopped` | the burrs stop | |
| `brewer_started` | the brewer takes over | |
| `pour_started` | each pour begins | `pour_index` (0-based) |
| `bypass_started` | a bypass pour begins | |
| `brew_ended` | the brew sequence finishes | |
| `error_no_water` / `error_no_beans` / `error_dose_water` / `error_gear_position` | a fault is reported (`error_no_water` only outside a brew Home Assistant started) | |
| `water_low` | the low-water switch trips during a brew Home Assistant started | `enough_to_finish`, `water_left_ml`, `water_needed_ml`, `water_short_ml` |
| `water_paused` | a brew pauses because the water ran out, whoever started it | `water_needed_ml`, for a brew Home Assistant started |
| `water_refilled` | the switch reports water again while it is paused | |

**Bus events** come from the live session and fire **only while the Connect switch is on**:

| Event | Fired when | Data |
|---|---|---|
| `xbloom_brew_started` | the machine accepts the brew (also fires with Connect off); a refused brew fires `xbloom_brew_failed` instead | `recipe_name`, `total_pours`, `recipe_water_ml`, `pours` (each pour's running water total `water_ml`, the wait after it `wait_s`, and what it pours: `volume_ml`, `temperature_c`, `pattern`, `flow_rate`), `settings` (`grind`, `water_ml`, `ratio`, `temperature_c` and `flow_rate` when every pour shares them, `first_pour_c`, `dose_g`), `cup_type` |
| `xbloom_connect_ready` / `_connecting` / `_failed` / `_stopped` / `_auto_stopped` | the live session changes state | `reason` on failures and stops; `for_recipe: true` on connecting and ready when the session was opened only to send a picked recipe |
| `xbloom_scale_weight_stable` | the weight settles while you're on the scale | `weight_g`, `unit` |
| `xbloom_grinder_knob_changed` | a grinder knob is turned | `parameter`, `value` |
| `xbloom_brewer_setting_changed` | a brewer setting is changed | `setting`, `value`, `value_name` |
| `xbloom_module_entered` | you move to another module | `module` |
| `xbloom_mode_changed` | Auto/Pro is switched | `mode` |
| `xbloom_scale_tared` | the scale is tared | |
| `xbloom_recipe_card_scanned` | an xPod card is read | `pod_id` |
| `xbloom_recipe_prepared` | the machine has accepted a recipe sent ahead of its start, so its button or Start Brew begins it at once | `recipe_name` |
| `xbloom_recipe_not_prepared` | a picked recipe could not be sent to the machine | `reason` (the same codes as `xbloom_brew_failed`), `recipe_name` |
