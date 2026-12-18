# Automations

There are two ways to get spoken brew announcements: create an automation
from a ready-made blueprint, or write your own. Most people want the
blueprints.

The events and states an automation can trigger on are listed in
[Events](events.md).

## Ready-made blueprints

The blueprints come with the integration and are installed with it: open
**Settings → Automations & Scenes → Blueprints**, pick one, and choose
**Create automation**. Each is set up entirely through its form — pick where it
speaks and a language — with no YAML to edit.

Updating the integration updates the blueprints too, and the automations built
on them keep their settings. A blueprint you have edited yourself is left as
it is; Home Assistant shows a repair notice when a newer one is available.

| Blueprint | What it does | Import |
|---|---|---|
| **Brew announcements** | Announces the coffee ready, or a brew that could not start, to the whole home; the brew starting, each step of it, and a cancellation can go to a speaker by the machine, the only one that says the recipe name. With Coffee Lab on, what to notice in the cup is said with its being ready, when there is anything, and **Phone for what to notice** sends it to a phone too. | [Import][bp-brew] |
| **Live-session announcements** | Speaks live feedback while you turn the machine's knobs — weight, grind size, temperature, which module you're on. Needs the **Connect** switch on. | [Import][bp-live] |
| **Machine fault announcements** | Speaks up when the water is too low to finish a brew and by how much, when a brew pauses for water, when the grinder is out of beans, or when the machine reports a dose or gear problem. | [Import][bp-fault] |
| **Brew story announcements** | Speaks the brew story as it appears, in the story's own language: the bag's part and the teaser for the next cup, or every story part, as the **Spoken story parts** select says. Never the line about each pour. Needs **Brew Stories** on. | [Import][bp-story] |
| **Ask how the coffee was** | With Coffee Lab on, asks how each coffee was a quarter of an hour after the last cup: on a phone, with Keep it like this / Close, needs a tweak / Doesn't suit this coffee buttons, or aloud through a voice assistant that keeps the answer and what was said about the taste. | [Import][bp-rating] |

[bp-brew]: https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2FAlshekhi%2Fxbloom-studio%2Fmain%2Fcustom_components%2Fxbloom%2Fblueprints%2Fbrew_announce.yaml
[bp-live]: https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2FAlshekhi%2Fxbloom-studio%2Fmain%2Fcustom_components%2Fxbloom%2Fblueprints%2Flive_control_announce.yaml
[bp-fault]: https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2FAlshekhi%2Fxbloom-studio%2Fmain%2Fcustom_components%2Fxbloom%2Fblueprints%2Fmachine_fault_announce.yaml
[bp-rating]: https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2FAlshekhi%2Fxbloom-studio%2Fmain%2Fcustom_components%2Fxbloom%2Fblueprints%2Frating_ask.yaml
[bp-story]: https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fraw.githubusercontent.com%2FAlshekhi%2Fxbloom-studio%2Fmain%2Fcustom_components%2Fxbloom%2Fblueprints%2Fstory_announce.yaml

The **Import** links are only needed without the integration installed, for
example to try a blueprint elsewhere. The files are in
[`custom_components/xbloom/blueprints/`](../custom_components/xbloom/blueprints/).

**The announcement blueprints speak through whatever you have.** Under **How to
announce**, **Announce with** offers four choices:

- **Alexa** — via the [Alexa Media Player](https://github.com/alandtse/alexa_media_player) custom integration.
- **Speaker (TTS)** — any TTS engine (Piper, Google Translate, Cloud) on any media player.
- **Notification** — any `notify.*` service, so the text arrives as a phone notification instead of speech.
- **Script** — a script of your own that already decides how your home speaks
  (which speakers, when to stay quiet), so the blueprints follow the same rules
  as everything else. It is started with `message`, `targets` (the speakers
  chosen in the blueprint), `language` (`en` or `ar`, empty for a story part),
  `alexa_type` (`tts`, or `announce` for a chime first), `kind` (`announcement`
  or `story`) and `problem` (`true` for a brew that could not start or finish,
  or a machine fault). The speakers may be left empty for the script to choose.
  Its turn still comes after the message before it; give the script mode
  `queued` or `parallel`, since one in the default `single` mode drops a message
  that arrives while it is still speaking.

**They never talk over each other.** Every one of them speaks through
`xbloom.announce`, one message at a time: each waits until the one before it,
from any of them, has been said. Brew, fault and live-session messages go
before a story part; a story part that waited past its moment is dropped
rather than said late, and a spoken rating question starts once the
announcements are quiet. Your own automations can join the same line by
calling `xbloom.announce` instead of speaking directly.

All of them but the story announcements are **bilingual, English or Arabic**, chosen per automation; the story is spoken in the language it is told in (**Story language**). You can
create more than one automation from a blueprint — for example, English on one
speaker and Arabic on another. Each blueprint's entities are filled in for you
under **xBloom entities**, collapsed.

**Ask how the coffee was** asks in one of two ways. **Phone** needs the Home
Assistant companion app; a tap on a button keeps the verdict. **Voice
assistant** needs a voice assistant that can start a conversation, whose
conversation agent has the **xBloom Studio** tools turned on — it asks, listens,
and keeps the verdict and anything said about the taste. Cups of the same
coffee brewed close together are asked about once, and a coffee already rated
on the dashboard or to another assistant is not asked about at all.

### What the brew announcements say, and where

The brew blueprint has two sets of speakers:

- **Speakers for the whole home** hear the coffee being ready, a brew that
  could not start (with the reason, such as not enough water for the
  recipe), and a brew whose ending never came. With Alexa these play with its
  announcement chime.
- **Speakers by the machine** — optional — hear the brew starting, the
  pouring starting once grinding is done, each pour, a pause and a resume (a
  pause for water is spoken by the fault announcements), and a cancelled brew.
  After a brew that ran the water low, they also hear how much is left, in the
  same announcement as the coffee being ready; with none set, every speaker
  hears it.
  These speakers are the only ones that say the recipe name; the rest of the
  home hears that the coffee is ready, not which one. With Alexa, the pouring,
  the pours and pauses play without the chime. Leave this empty to announce
  everything on the whole-home speakers.

Under **What to announce**, **Say the recipe name** names it at the start and
the end, and **Announce each pour** adds "pour 2 of 4" for each pour after the
first, with the final one said as the last pour. **Say how long the brew took**
adds the time from the first pour to the end — "It took 3 minutes and 12
seconds" — to the coffee being ready, on the speakers by the machine only.

### The live-session announcements

While Connect is on, they speak the knobs you turn, the screen you move to, the
scale weight and a recipe card being read — and, when you pick a recipe, that
it reached the machine, naming only what you changed from the saved recipe
("dose 15 grams, water 240 millilitres"), or that it could not be sent and why.
**Stay quiet about connecting for a picked recipe** keeps the connection itself
unannounced when picking a recipe opened it.

## Write your own

The blueprints cover the common jobs. Write your own if you want different
wording, a different service, or a trigger they don't offer. These are the
starting points people ask for most.

Every example speaks through `tts.speak`. Replace that action with any `notify.*`
service to get a phone notification instead — the triggers and templates are the
same either way.

### Announce the brew from start to finish

The main one. Without it a brew is silent: the machine grinds, pauses, pours, and finishes
with nothing to tell you which stage you're at or when to come back. This narrates the whole
cycle, and names the recipe if Home Assistant started the brew.

```yaml
alias: Narrate the xBloom brew
triggers:
  - trigger: event
    event_type: xbloom_brew_started
    id: started
  - trigger: state
    entity_id: sensor.xbloom_studio_brew_status
    to: grinding
    id: grinding
  - trigger: state
    entity_id: sensor.xbloom_studio_brew_status
    to: brewing
    id: pouring
  - trigger: state
    entity_id: sensor.xbloom_studio_brew_status
    to: done
    id: ready
actions:
  - variables:
      message: >-
        {% if trigger.id == 'started' %}
          Starting {{ trigger.event.data.get('recipe_name') or 'your coffee' }}
        {% elif trigger.id == 'grinding' %}Grinding the beans
        {% elif trigger.id == 'pouring' %}Pouring
        {% else %}Your coffee is ready{% endif %}
  - action: tts.speak
    target:
      entity_id: tts.piper
    data:
      media_player_entity_id: media_player.kitchen
      message: "{{ message }}"
```

The three status triggers work whether you started the brew from Home Assistant or by hand
on the machine. The `xbloom_brew_started` trigger is the only one that knows the recipe
name, and it fires only for brews Home Assistant started.

**Want just the ending?** Keep the `ready` trigger and drop the other three.

### Say something when the machine needs you

A brew that stalls because the tank ran dry looks exactly like a brew that's still working.
This is the difference between waiting two minutes and waiting twenty.

```yaml
alias: xBloom needs attention
triggers:
  - trigger: state
    entity_id: sensor.xbloom_studio_machine_status
conditions:
  # Low water the brew under way will finish on needs nobody.
  - condition: template
    value_template: >-
      {{ trigger.to_state.state not in ['ok', 'unknown', 'unavailable']
         and not (trigger.to_state.state == 'no_water'
                  and trigger.to_state.attributes.get('water_enough_to_finish')) }}
actions:
  - action: tts.speak
    target:
      entity_id: tts.piper
    data:
      media_player_entity_id: media_player.kitchen
      message: >-
        {% set s = trigger.to_state.state %}
        {% if s == 'no_water' %}The xBloom's water is low
        {% elif s == 'no_beans' %}The xBloom is out of beans
        {% elif s == 'gear_position_error' %}Check the xBloom's dripper position
        {% else %}The xBloom reported a dose or water problem{% endif %}
```

### Start the coffee without walking to the machine

`xbloom.start_brew` with no fields brews whatever `select.xbloom_studio_recipe` is set to,
which is all a dashboard button or a voice assistant needs. The optional fields rescale the
recipe **for that brew only** — your saved recipe is never modified.

```yaml
alias: Morning coffee
triggers:
  - trigger: time
    at: "06:45:00"
conditions:
  - condition: state
    entity_id: sensor.xbloom_studio_brew_status
    state: idle
actions:
  - action: xbloom.start_brew
    data:
      recipe_name: Ethiopia Yirgacheffe
      dose: 18
      ratio: 16
```

`grind_size` overrides the grind for one brew, and `use_preground: true` skips the grinder
entirely. `temperature` puts the first pour at that temperature and moves the other pours
by the same amount, so a recipe that cools down over its pours still does. 20 and 98 are
the RT and BP settings and put every pour on them; pours on the first pour's setting follow it.
Drop the `data:` block completely to just brew the selected recipe as saved.

> The **Connect** switch holds the Bluetooth link open so the machine can stream live
> feedback. While it's on, the official iOS app can't connect. Turn it off when you're done
> if you want to use the app.
