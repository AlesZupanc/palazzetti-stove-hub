"""stovemaster/voice.py: sentences (as Siri dictates them) -> stove commands."""

import datetime as dt
import os
import time
import unittest

import helpers  # noqa: F401  (puts the project on the path)

from stovemaster import voice, voice_plain


NOW = dt.datetime(2026, 11, 21, 21, 0)          # a Saturday, 21:00


def parse(text, setpoint=21.0):
    return voice.parse(text, setpoint)


def timers(text):
    return voice.parse(text, 21.0, NOW)


def off_in(minutes):
    return [("timer", {"action": "off", "in": minutes})]


def at(action, day, hhmm, **settings):
    return [("timer", dict({"action": action, "at": f"2026-11-{21 + day}T{hhmm}"}, **settings))]


TIMER_HINT = 'Try: "turn off in 2 hours", "turn on at 6:30" or "cancel the timer".'
PLAIN_HINT = "Try: turn on and set the temperature to 22 degrees."


def answer(text, now=NOW):
    """What the hub says to a sentence it refuses (None when it is understood)."""
    try:
        voice.parse(text, 21.0, now)
    except voice.NotUnderstood as e:
        return voice.sorry(text, e)


class Sentences(unittest.TestCase):
    def test_what_the_user_says(self):
        cases = {
            "Turn on stove and set temperature to 23 degrees.": [("setpoint", 23.0), ("on", None)],
            "turn on the stove and set the temperature to 23 degrees": [("setpoint", 23.0), ("on", None)],
            "Set it to 22.5°, fan auto and power 4": [("setpoint", 22.5), ("power", 4), ("fan", 7)],
            "turn on, set temperature to 23,5 and then fan high": [("setpoint", 23.5), ("fan", 6), ("on", None)],
            "turn on stove, fan three, temperature twenty-two": [("setpoint", 22.0), ("fan", 3), ("on", None)],
            "Please turn it on at 21": [("setpoint", 21.0), ("on", None)],
            "start at level 2": [("power", 2), ("on", None)],
            "turn off": [("off", None)],
            "Stop the stove.": [("off", None)],
            "shut it down": [("off", None)],
            "put the fire out": [("off", None)],
            "switch off the fan and stop": [("fan", 0), ("off", None)],
            "set the temperature to twenty three point five": [("setpoint", 23.5)],
            "make it twenty two and a half": [("setpoint", 22.5)],
            "fan speed two": [("fan", 2)],
            "turn the fan on": [("fan", 7)],
            "power level three": [("power", 3)],
            "put the fire on maximum": [("power", 5)],
        }
        for text, commands in cases.items():
            self.assertEqual(parse(text), (commands, False), text)

    def test_warmer_and_colder_start_from_the_current_target(self):
        self.assertEqual(parse("two degrees warmer")[0], [("setpoint", 23.0)])
        self.assertEqual(parse("a bit colder please")[0], [("setpoint", 20.5)])
        self.assertEqual(parse("turn the heat down")[0], [("setpoint", 20.0)])
        self.assertEqual(parse("set it to 22 and then one degree warmer")[0], [("setpoint", 23.0)])
        read = []
        self.assertEqual(voice.parse("turn it up", lambda: read.append(1) or 19.5)[0], [("setpoint", 20.5)])
        self.assertEqual(voice.parse("turn on", lambda: read.append(1))[0], [("on", None)])
        self.assertEqual(read, [1])                         # the stove is asked only when needed
        with self.assertRaises(voice.NotUnderstood):
            voice.parse("warmer", None)                     # unknown target: do not guess

    def test_questions(self):
        for text in ("how is the stove", "What's the temperature?", "Is the stove on?", "status"):
            self.assertEqual(parse(text), ([], True), text)
        self.assertEqual(parse("turn on and tell me the temperature"), ([("on", None)], True))

    def test_anything_unclear_does_nothing(self):
        for text in ("turn on and banana", "", "   ", "please", "set to 80", "fan 2.5"):
            with self.assertRaises(voice.NotUnderstood, msg=text):
                parse(text)
        self.assertIn("banana", voice.sorry("x", voice.NotUnderstood("banana")))
        self.assertIn("Nothing was changed", voice.sorry("x", voice.NotUnderstood("banana")))

    def test_the_last_word_counts(self):
        self.assertEqual(parse("turn on and off")[0], [("off", None)])
        self.assertEqual(parse("fan 2, no fan 4")[0], [("fan", 4)])


class Timers(unittest.TestCase):
    def check(self, cases, wants=False):
        for text, commands in cases:
            self.assertEqual(timers(text), (commands, wants), text)

    def test_in_some_time(self):
        self.check([
            ("turn off in two hours", off_in(120)),
            ("turn the stove off in 2 hours", off_in(120)),
            ("switch it off in 2 h", off_in(120)),
            ("in an hour and a half turn off", off_in(90)),
            ("in ninety minutes switch off", off_in(90)),
            ("turn off in fifty minutes", off_in(50)),
            ("in half an hour turn off", off_in(30)),
            ("stop in 30 minutes", off_in(30)),
            ("set a timer to turn off in 2 hours", off_in(120)),
            ("Turn off in 2 hours and 30 minutes.", off_in(150)),
            ("turn off in two hours and a half", off_in(150)),
            ("turn off in a quarter of an hour", off_in(15)),
            ("turn off in a couple of hours", off_in(120)),
            ("In two hours, turn off the stove.", off_in(120)),
            ("set a timer for 2 hours to turn off", off_in(120)),
            ("turn on in an hour", [("timer", {"action": "on", "in": 60})]),
        ])

    def test_at_a_time(self):
        self.check([
            ("turn off at 23:00", at("off", 0, "23:00")),
            ("turn off at eleven pm", at("off", 0, "23:00")),
            ("turn off at 11", at("off", 0, "23:00")),                 # the sooner of 11:00 and 23:00
            ("turn off at half past ten", at("off", 0, "22:30")),
            ("turn off at midnight", at("off", 1, "00:00")),
            ("turn off at noon", at("off", 1, "12:00")),
            ("turn off at 11 tonight", at("off", 0, "23:00")),
            ("turn on at 6:30", at("on", 1, "06:30")),
            ("turn on at six thirty", at("on", 1, "06:30")),
            ("turn on at 6.30", at("on", 1, "06:30")),
            ("turn on at 6 am", at("on", 1, "06:00")),
            ("turn on at 6 a.m.", at("on", 1, "06:00")),
            ("turn on at 6pm", at("on", 1, "18:00")),
            ("Turn on at 6:30\u202fPM.", at("on", 1, "18:30")),
            ("turn on at quarter to seven", at("on", 1, "06:45")),
            ("turn on at 1800", at("on", 1, "18:00")),
            ("turn on at 21:00", at("on", 1, "21:00")),                # (not 21:00 today: that is now)
            ("turn on tomorrow at 7", at("on", 1, "07:00")),
            ("turn on tomorrow morning at 7", at("on", 1, "07:00")),
            ("turn on tomorrow night at 8", at("on", 1, "20:00")),
        ])

    def test_settings_go_with_an_on_timer(self):
        self.check([
            ("turn on at 6:30 with 22 degrees", at("on", 1, "06:30", setpoint=22.0)),
            ("turn on at 6:30 and set the temperature to 22", at("on", 1, "06:30", setpoint=22.0)),
            ("turn on at 6:30 with level 4 and fan 3", at("on", 1, "06:30", power=4, fan=3)),
            ("set the temperature to 23 and turn on at 6:30 with 22 degrees", at("on", 1, "06:30", setpoint=22.0)),
            ("turn on at 6:30 with 22 degrees and set the temperature to 23", at("on", 1, "06:30", setpoint=23.0)),
            ("turn on in 2 hours 22 degrees", [("timer", {"action": "on", "in": 120, "setpoint": 22.0})]),
            # with a switch now, the other settings are sent now; an off timer takes none
            ("set it to 22 and turn off in 2 hours", [("setpoint", 22.0)] + off_in(120)),
            ("turn off and turn on at 6:30 with 22 degrees",
             [("off", None)] + at("on", 1, "06:30", setpoint=22.0)),
        ])

    def test_for_some_time(self):
        self.check([
            ("turn on for 2 hours", [("on", None)] + off_in(120)),
            ("keep it on for two hours", [("on", None)] + off_in(120)),
            ("turn on and off in 2 hours", [("on", None)] + off_in(120)),
            ("turn on for 2 hours with 22 degrees", [("setpoint", 22.0), ("on", None)] + off_in(120)),
            ("turn on at 6:30 for 2 hours", at("on", 1, "06:30", **{"for": 120})),
            ("turn off for an hour", [("off", None), ("timer", {"action": "on", "in": 60})]),
            ("turn on in 30 minutes for an hour", [("timer", {"action": "on", "in": 30, "for": 60})]),
        ])

    def test_cancel(self):
        self.check([
            ("cancel the timer", [("cancel", "all")]),
            ("stop the timer", [("cancel", "all")]),
            ("turn off the timer", [("cancel", "all")]),
            ("delete the timer", [("cancel", "all")]),
            ("cancel all timers", [("cancel", "all")]),
            ("cancel the off timer", [("cancel", "off")]),
            ("don't turn off", [("cancel", "off")]),
            ("cancel the on timer", [("cancel", "on")]),
            ("don't turn it on", [("cancel", "on")]),
            ("cancel the off timer and cancel the on timer", [("cancel", "all")]),
            ("cancel the timer and turn off", [("cancel", "all"), ("off", None)]),
        ])

    def test_questions_about_the_timers(self):
        for text in ("when does the stove turn off", "is there a timer", "what time does it switch on",
                     "what's the timer", "is the stove going to turn off", "When will it switch off?"):
            self.assertEqual(timers(text), ([], "timer"), text)
        self.assertEqual(timers("how is the stove and when does it turn off"), ([], True))
        with self.assertRaises(voice.NotUnderstood):        # a question with a command: never half of it
            timers("cancel the timer and tell me the temperature")

    def test_a_time_not_understood_does_nothing(self):
        # never an immediate on or off instead: the whole sentence does nothing
        for text in ("turn off in 10", "turn off tonight", "turn off later", "start a timer", "set a timer for two hours",
                     "turn off in 8 days", "set it to 22 in an hour", "turn the heat down in two hours",
                     "a bit warmer at 6", "cancel", "cancel that", "turn off in 25 hours", "turn on in 2 hours at 7",
                     "turn on monday at 7", "turn off today", "turn on next week", "turn off soon", "turn off at 25",
                     "turn on tomorrow", "turn on tomorrow for 2 hours", "don't turn off at 11", "never turn it on",
                     "turn off in 2 hours with 22 degrees", "turn off for an hour with level 2", "in 2 hours",
                     "turn on and banana in 2 hours", "turn off, in 2 hours", "turn it on in 10 and off in 20"):
            with self.assertRaises(voice.NotUnderstood, msg=text):
                timers(text)
        for text in ("turn off tonight", "turn on at 7 and banana"):
            self.assertIn(TIMER_HINT, answer(text), text)
        self.assertIn("Try: turn on and set the temperature to 22 degrees.",
                      voice.sorry("x", voice.NotUnderstood("banana")))

    def test_a_condition_is_not_a_question(self):
        # "when ..., turn on" is a condition: nothing at all, never "on now"
        for text in ("When it's 6:30, turn on the stove.", "When I wake up, switch on the stove.",
                     "When I leave, turn it off."):
            with self.assertRaises(voice.NotUnderstood, msg=text):
                timers(text)
        self.assertEqual(timers("how long until it turns off"), ([], "timer"))
        self.assertEqual(timers("How long will the pellets last?"), ([], True))       # the state, as always
        with self.assertRaises(voice.NotUnderstood):        # a question with a command
            timers("What time is it? Turn off.")

    def test_for_and_then_the_other_way_does_nothing(self):
        # "on for 2 hours, then turn it off" must not switch it off now
        for text in ("Turn the stove on for two hours, then turn it off.", "turn it off for an hour and then turn it back on",
                     "turn on at 7 for 2 hours and then off", "turn off, then turn on for 2 hours"):
            with self.assertRaises(voice.NotUnderstood, msg=text):
                timers(text)

    def test_a_day_part_only_settles_a_12_hour_time(self):
        self.check([
            ("turn on tomorrow at noon", at("on", 1, "12:00")),
            ("turn on tomorrow at 12", at("on", 1, "12:00")),
            ("turn on tomorrow at 18:30", at("on", 1, "18:30")),
            ("turn on tomorrow at 1830", at("on", 1, "18:30")),
            ("turn off tonight at 12:30", at("off", 1, "00:30")),
            ("turn off at 1 tonight", at("off", 1, "01:00")),
            ("turn off at midnight tonight", at("off", 1, "00:00")),
            ("turn on tomorrow night at 1", at("on", 2, "01:00")),
        ])

    def test_more_ways_to_say_a_time(self):
        self.check([
            ("Turn the stove on at ten to seven", at("on", 1, "06:50")),
            ("turn on at twenty to seven", at("on", 1, "06:40")),
            ("turn on at twenty past six", at("on", 1, "06:20")),
            ("turn on at 5 to 7 pm", at("on", 1, "18:55")),
            ("turn on at about 7", at("on", 1, "07:00")),
            ("turn off at around 11", at("off", 0, "23:00")),
            ("turn on at midday", at("on", 1, "12:00")),
            ("turn on at 12 noon", at("on", 1, "12:00")),
            ("turn on the fire at 7", at("on", 1, "07:00")),
        ])
        for text in ("turn on at 7ish", "turn off in a bit", "turn on shortly", "turn off at bedtime",
                     "turn on with power at 4 pm", "turn on for the night"):
            with self.assertRaises(voice.NotUnderstood, msg=text):
                timers(text)

    def test_cancel_names_the_kind(self):
        self.check([
            ("cancel the timer that turns the stove on", [("cancel", "on")]),
            ("cancel the timer to turn the stove off", [("cancel", "off")]),
            ("cancel the timer that switches it off", [("cancel", "off")]),
        ])

    def test_the_old_sentences_stay_as_they_were(self):
        self.check([
            ("Please turn it on at 21", [("setpoint", 21.0), ("on", None)]),     # 13-40 alone: a temperature
            ("turn on at 18", [("setpoint", 18.0), ("on", None)]),
            ("turn it on at 21.5", [("setpoint", 21.5), ("on", None)]),
            ("turn on at 22 degrees", [("setpoint", 22.0), ("on", None)]),
            ("start at level 2", [("power", 2), ("on", None)]),
            ("set the fan at 3", [("fan", 3)]),                                # a setting alone: not a time
            ("put the power at 4", [("power", 4)]),
            ("fan 2, no fan 4", [("fan", 4)]),
            ("turn on and off", [("off", None)]),
            ("switch off the fan and stop", [("fan", 0), ("off", None)]),
            ("turn on with power at 4", [("power", 4), ("on", None)]),
            ("start the stove with the power at 2", [("power", 2), ("on", None)]),
            ("turn the stove off for the night", [("off", None)]),        # how long it stays off: off now
            ("turn off for the day", [("off", None)]),
        ])
        self.assertEqual(timers("how is the stove"), ([], True))

    def refused(self, *texts, now=NOW):
        for text in texts:
            with self.assertRaises(voice.NotUnderstood, msg=text):
                voice.parse(text, 21.0, now)

    def test_a_full_stop_ends_a_command(self):
        # Siri puts full stops between sentences: a time that starts the next one goes with it
        self.check([
            ("Turn the stove off. At 6:30, turn it on.", [("off", None)] + at("on", 1, "06:30")),
            ("Turn off the stove. Tomorrow at 7, turn it on.", [("off", None)] + at("on", 1, "07:00")),
            ("Turn it off. In 2 hours, turn it back on.", [("off", None), ("timer", {"action": "on", "in": 120})]),
            ("Turn the stove on. In two hours, turn it off.", [("on", None)] + off_in(120)),
            ("Turn off the stove! Turn it on at 6:30!", [("off", None)] + at("on", 1, "06:30")),
            ("Turn the stove on. Turn it off in 2 hours.", [("on", None)] + off_in(120)),
            ("Turn on the stove. Flame at 3.", [("power", 3), ("on", None)]),
            ("Set it to 22.5.", [("setpoint", 22.5)]),                       # a decimal point stays
            ("Turn on at 6.30.", at("on", 1, "06:30")),
            ("Set it to 21. 5 degrees.", [("setpoint", 21.0)]),              # not 5 °C: as it always was
            ("Make it 22. 5 degrees.", [("setpoint", 22.0)]),
            ("Turn it on at 7. 22 degrees.", at("on", 1, "07:00", setpoint=22.0)),
        ])
        self.refused("Turn off the stove. In 2 hours.",
                     "Set it at 22. Turn it off.",                    # "at 22" with an off: a time, so not understood
                     "Put it at 22. Start the stove at power 3.")     # no time: refused, as before the timers

    def test_a_full_stop_after_am_or_pm_ends_a_sentence(self):
        # "a.m." keeps its dots, so a capital letter after it starts the next sentence
        self.check([
            ("Turn it off at 11 p.m. Turn it on at 7 a.m.", at("on", 1, "07:00") + at("off", 0, "23:00")),
            ("Turn it on at 7 a.m. Fan auto.", at("on", 1, "07:00", fan=7)),
            ("Turn on the stove at 6 a.m. tomorrow.", at("on", 1, "06:00")),
            ("Turn off the stove at 11 p.m. Thanks.", at("off", 0, "23:00")),
            ("Turn on at 7 a.m. 22 degrees.", at("on", 1, "07:00", setpoint=22.0)),
        ])
        # without a sentence break, a timer with both switches in it: which one? (never the last word)
        self.refused("turn on the stove at 6 a.m. turn it off now.", "turn on at 6 turn it off",
                     "Turn it off at 11 turn it on",
                     "Turn on the stove at 6 a.m. Turn it off now.")     # a switch now after a timer: refused

    def test_a_time_alone_at_the_end_does_nothing(self):
        # "turn it off. at 23": never 23 °C and off now
        self.refused("Turn it off. At 23.", "Switch off. At 21.", "Turn the stove off. At twenty two.",
                     "Turn it off, at 23", "Turn it on. At 21.")

    def test_greetings_and_yes_are_not_commands(self):
        self.check([
            ("Good morning. Turn on the stove.", [("on", None)]),
            ("good morning turn on the stove", [("on", None)]),
            ("Good night, turn off the stove", [("off", None)]),
            ("Turn off the stove. Good night.", [("off", None)]),
            ("Turn off the stove good night", [("off", None)]),
            ("Yes. Turn it on.", [("on", None)]),
            ("Turn on? Yes", [("on", None)]),
            ("I am home. Turn on the stove.", [("on", None)]),
            ("Turn on the stove I am cold", [("on", None)]),                # "am" is not a time
            ("Turn it on after all", [("on", None)]),
            ("Make it warmer I am freezing", [("setpoint", 22.0)]),
            ("Turn it off. Thanks Siri.", [("off", None)]),
            ("I'm going to bed. Turn it off.", [("off", None)]),
            ("Turn on the stove. It's cold.", [("on", None)]),
            ("Alright. Turn it on.", [("on", None)]),
        ])
        # a time word on its own, or a condition the hub cannot check: nothing at all
        self.refused("Morning. Turn on the stove.", "Is the stove on? If not, turn it on.", "turn on in the am",
                     "I'm leaving at 7. Turn off the stove.")

    def test_with_the_fire_at_a_number_is_the_power(self):
        self.check([
            ("Turn on the stove with the fire at 3", [("power", 3), ("on", None)]),
            ("Turn on the stove with the flame at 3", [("power", 3), ("on", None)]),
            ("Light the stove with the flame at 2", [("power", 2), ("on", None)]),
            ("start with the flame at 4", [("power", 4), ("on", None)]),
            ("Turn it on with the fire at 4.", [("power", 4), ("on", None)]),
            ("turn on the fire at 7", at("on", 1, "07:00")),                # the fire is what is switched on
            ("light the fire at 6:30", at("on", 1, "06:30")),
            ("turn on the heat at 7", at("on", 1, "07:00")),
            ("Turn off the fire at 11", at("off", 0, "23:00")),
            ("Put out the fire at 11", at("off", 0, "23:00")),
            ("Extinguish the fire at 11", at("off", 0, "23:00")),
        ])
        self.refused("turn on the flame at 7", "set the heat at 12", "heat at 9")    # at 9: 9 °C or 09:00?

    def test_a_question_never_drops_a_command(self):
        # "how long has it been on": the state, as always; with a command in it: nothing, and it says so
        for text in ("how long has the stove been on", "how long has it been burning", "how long was it on",
                     "Did the stove turn on at 6?", "Was the stove on at 6?"):
            self.assertEqual(timers(text), ([], True), text)
        for text in ("Will the stove be on at 6?", "Will it be off at 11?",
                     "Is the timer off?", "Are the timers off?", "When does the timer turn the stove off?",
                     "When will the timer switch it on?", "What time will the timer turn it off?"):
            self.assertEqual(timers(text), ([], "timer"), text)
        self.assertEqual(timers("Will you turn it off at 11?"), (at("off", 0, "23:00"), False))
        self.assertEqual(timers("turn the timer off"), ([("cancel", "all")], False))
        self.refused("how long has it been on turn it off", "what time is it turn it off",
                     "how long does it take to warm up turn it on",
                     # other questions with a time, and a question with a command: nothing
                     "how long ago did it turn on", "how long is it on", "Why didn't the stove turn on at 6?",
                     "Did you cancel the timer?", "Should I turn it on at 6?",
                     "Is there a timer that will switch it off?",
                     "turn on, how long has it been on", "How long has it been on. Turn it off.")

    def test_a_timer_and_a_for_that_do_not_fit_do_nothing(self):
        self.refused("Turn on at 6 and keep it on for 2 hours",          # never on now
                     "Turn on in 2 hours and keep it on for an hour", "Turn it off at 11 and keep it off for 8 hours",
                     "turn off at 11 and turn on at 6:30 for 2 hours",    # which off timer?
                     "turn on at 6:30 for 2 hours and off at 11", "turn on for 2 hours and turn off at 9",
                     "turn off for an hour and turn on at 7",
                     "turn off at 11 pm and turn on at 11 pm", "turn off in 2 hours and turn on at 23:00",  # one minute
                     "Keep it on for 2 hours and turn it on again at 7")     # "for" and another timer

    def test_a_switch_now_after_a_timer_for_the_same_switch_does_nothing(self):
        # the time of the switch was said: "keep it off" is not "off now"
        self.refused("Turn off at 11 and keep it off", "Turn it off at 11 and leave it off",
                     "Turn on at 6:30 and leave it on", "Switch on at 7 and stay on", "Turn it off at 11. Keep it off.")

    def test_an_on_timer_and_then_an_earlier_off_timer_do_nothing(self):
        # at 21:00 "on at 7 and off at 11" would be off tonight, then on with nothing to switch it off
        self.refused("Turn on at 7 and off at 11", "Turn the stove on at 7 and turn it off at 10",
                     "Turn on at 7 and turn off after 2 hours", "Turn on at 7, then turn off after an hour")
        self.check([
            ("Turn off at 11 and on at 7", at("on", 1, "07:00") + at("off", 0, "23:00")),
            ("Switch on at 6:30 and turn off at 8:30", at("on", 1, "06:30") + at("off", 1, "08:30")),
        ])
        self.assertEqual(voice.parse("turn on at 7 and off at 11", 21.0, NOW.replace(hour=5))[0],
                         at("on", 0, "07:00") + at("off", 0, "11:00"))

    def test_a_number_besides_at_n_makes_it_a_time(self):
        self.check([
            ("Turn on at 21 for 2 hours", at("on", 1, "21:00", **{"for": 120})),
            ("Switch it on at 20 for an hour", at("on", 1, "20:00", **{"for": 60})),
            ("Please turn it on at 21", [("setpoint", 21.0), ("on", None)]),  # alone: 21 °C, as always
            ("turn on at 6:30 with power at 3", at("on", 1, "06:30", power=3)),
        ])
        self.refused("Turn on at 18 in an hour", "Turn on at 6 so the room is warm at 7", "Turn on at 6 or at 7",
                     "Turn the stove on at 6 so it's warm by 7", "Turn on at 6:30 at 20")     # two "at": refused

    def test_cancel_without_the_word_timer_does_nothing(self):
        # never that switch, nor its timer ("cancel turning on" used to switch on now)
        self.refused("Cancel the switch on at 6", "Skip turning on at 6", "Cancel switching off at 11",
                     "No need to turn it off at 11", "There's no need to switch off at 11", "Stop it from turning off at 11",
                     "Stop the stove from turning on at 6", "Cancel turning the stove on", "Cancel turning off",
                     "Forget about turning off", "No need to turn it off")

    def test_a_cancel_that_names_the_switch_in_other_words_does_nothing(self):
        # never both timers ("cancel the start timer" used to cancel the off timer too)
        self.refused("Cancel the timer to shut it down", "Cancel the stop timer",
                     "Cancel the shutdown timer", "Cancel the timer to light the stove", "Cancel the start timer",
                     "Cancel the timer to turn the stove back on")
        self.refused("Cancel the timer on the stove")           # (the on timer?)
        self.check([("Cancel the timer for turning on", [("cancel", "on")]),
                    ("Cancel the timer for turning off", [("cancel", "off")]), ("Stop the timer", [("cancel", "all")]),
                    ("Turn the on timer off", [("cancel", "on")]), ("Turn the off timer off", [("cancel", "off")])])

    def test_a_cancel_that_names_a_time_but_no_kind_does_nothing(self):
        self.refused("Cancel tomorrow's timer", "Cancel tonight's timer", "Cancel the 7 o'clock timer",
                     "Cancel the timer for tomorrow", "Remove the morning timer",
                     "cancel the timer to switch the stove on tomorrow")
        self.check([("cancel the timer to switch the stove on", [("cancel", "on")]),
                    ("cancel both timers", [("cancel", "all")])])

    def test_times_not_understood_do_nothing(self):
        # these used to set the hour as the target, or switch now
        self.refused("Turn on at half six", "Turn on at like 7", "Turn on from 7 to 9", "Heat the room from 6 to 8",
                     "Turn it on for 2 hours from 7 to 9", "Turn on at nineteen hundred", "Heat the room by 7",
                     "Make it warm by 6", "Warm it up by 7", "Set it to 22 by 7", "Turn the heat up around 6",
                     "Set it to 22 around 7", "Turn off late", "Turn on early", "Turn on at first light",
                     "Turn the power down for an hour",                     # a lower power, or off and on again?
                     "Turn off the timer and the stove",                    # not only the timer
                     "turn the heat up by 2", "set it to around 22")       # (by 2 o'clock? around 22:00?)
        self.check([("warm it up by 2 degrees", [("setpoint", 23.0)])])

    def test_tonight_and_this_morning_are_today(self):
        self.refused("Turn on tonight at 7", "Turn on at 7 tonight", "Turn on this evening at 8",
                     "Turn on this morning at 7", "Turn on this afternoon at 3")         # passed: not tomorrow
        self.check([("Turn off tonight at 11", at("off", 0, "23:00")), ("Turn off tonight at 2", at("off", 1, "02:00"))])
        morning = NOW.replace(hour=9)
        self.assertEqual(voice.parse("turn on tonight at 7", 21.0, morning)[0], at("on", 0, "19:00"))
        self.refused("Turn on this morning at 7", now=morning)

    def test_midnight_after_a_night_is_the_next_date(self):
        self.check([
            ("Turn off tomorrow night at midnight", at("off", 2, "00:00")),       # as "tomorrow night at 12"
            ("Turn off tomorrow night at 12", at("off", 2, "00:00")),
            ("Turn on tomorrow evening at midnight", at("on", 2, "00:00")),
            ("Turn off tomorrow night at 0:30", at("off", 2, "00:30")),
        ])
        self.refused("turn off tomorrow at midnight", "Turn on tomorrow morning at 12",     # which one?
                     "Turn on at 12 in the morning")

    def test_at_13_to_40_is_a_time_when_the_sentence_has_a_timer_or_a_temperature(self):
        morning = NOW.replace(hour=7)
        self.assertEqual(voice.parse("Turn on at 18 and off at 23", 21.0, morning)[0],
                         at("on", 0, "18:00") + at("off", 0, "23:00"))       # never 18 °C and on now
        self.check([
            ("Turn off at 23 and on at 18", at("on", 1, "18:00") + at("off", 0, "23:00")),
            ("Turn it on at 19. 22 degrees.", at("on", 1, "19:00", setpoint=22.0)),
            ("Set it to 22 and turn it on at 21", at("on", 1, "21:00", setpoint=22.0)),
            ("Turn it on at 21 and set the fan to 3", [("setpoint", 21.0), ("fan", 3), ("on", None)]),
        ])
        self.refused("Turn on at 18 and off at 23")                       # at 21:00: off first, then on
        # no time word, no off, no other temperature: as before the timers (the first number, 22 °C)
        self.check([("Put it at 22. Turn it on at 21.", [("setpoint", 22.0), ("on", None)])])

    def test_the_answer_says_why(self):
        self.assertEqual(answer("Turn on tonight at 7"),
                         "Sorry, \u201cturn on tonight at 7\u201d: that time has passed. Nothing was changed.")
        self.assertEqual(answer("Turn on at 7 and off at 11"),
                         "Sorry, \u201cturn on at 7 and off at 11\u201d: the stove would be switched off first, "
                         "and then on. Nothing was changed.")
        self.assertIn("on and off at the same minute", answer("turn off at 11 pm and turn on at 11 pm"))
        self.assertIn("there can be only one off timer", answer("turn off at 11 and turn on at 6:30 for 2 hours"))
        # any other sentence with a time that is not understood: one hint, the ways to say a timer
        for text in ("Cancel turning off", "Undo the timer", "Cancel the start timer",
                     "Cancel the timer to shut it down", "Cancel tomorrow's timer", "Don't forget to turn it off at 11",
                     "is the timer banana"):
            self.assertTrue(answer(text).endswith(f"Nothing was changed. {TIMER_HINT}"), (text, answer(text)))

    def test_the_hint_names_a_timer_only_for_a_time(self):
        for text in ("power at 6", "set the power at 0", "turn on with power at 7", "turn on at 41", "i am cold"):
            self.assertTrue(answer(text).endswith(PLAIN_HINT), (text, answer(text)))
        for text in ("turn off tonight", "turn on at 7 and banana", "turn on at 6 or at 7", "make it warm by 6"):
            self.assertTrue(answer(text).endswith(TIMER_HINT), (text, answer(text)))
        self.assertIn(PLAIN_HINT, voice.sorry("x", voice.NotUnderstood("banana")))
        self.assertIn(TIMER_HINT, voice.sorry("x", voice.NotUnderstood("banana", timed=True)))

    # -- round 4 ------------------------------------------------------------------
    def test_with_the_temperature_at_n_is_the_temperature(self):
        # also in a part that switches: never an on timer at 22:00 instead
        self.check([
            ("Turn it on with the temperature at 22 and turn it off in 2 hours",
             [("setpoint", 22.0), ("on", None)] + off_in(120)),
            ("Turn on the stove now with the temperature at 21 for 2 hours", [("setpoint", 21.0), ("on", None)] + off_in(120)),
            ("Start the stove with the temperature at 22, and set it to 23 degrees.", [("setpoint", 23.0), ("on", None)]),
            ("Turn the stove on with the heat at 22 and off at 11 pm", [("setpoint", 22.0), ("on", None)] + at("off", 0, "23:00")),
            ("Turn on the stove with the temperature at 22. Turn it off at midnight.",
             [("setpoint", 22.0), ("on", None)] + at("off", 1, "00:00")),
            ("Turn the stove on with the temperature at 22 and cancel the timer",
             [("cancel", "all"), ("setpoint", 22.0), ("on", None)]),
            ("turn on the heat at 7", at("on", 1, "07:00")),                 # the heat is what is switched on
        ])
        self.assertEqual(voice.parse("Switch on for 60 minutes with the heat at 22", 21.0, NOW.replace(hour=7))[0],
                         [("setpoint", 22.0), ("on", None)] + off_in(60))
        # "with the temperature at 22" is the temperature, so "at twenty three" is the time
        self.check([("Turn on with the temperature at 22 at twenty three", at("on", 0, "23:00", setpoint=22.0))])

    def test_a_setting_with_a_time_does_nothing(self):
        # "fan auto at 7" used to drop the time, and the other part switched the stove on now
        self.refused("Turn on the stove with 22 degrees and fan auto at 7", "Turn on the stove, fan auto at 6",
                     "Turn on the stove with 22 degrees and the fan on auto at 7",
                     "Turn on the stove with 22 degrees and fan high at 7", "Light the stove at 22 degrees, fan auto at 11",
                     "Turn on the stove and set the fan to auto at 7", "Turn on the stove on maximum at 6:30")
        self.check([("Turn on the stove, fan auto", [("fan", 7), ("on", None)]), ("set the fan at 3", [("fan", 3)]),
                    ("fan speed at 2", [("fan", 2)]),
                    ("Fire up the stove at 5", at("on", 1, "05:00")),            # "fire up" switches on
                    ("fan auto 3", [("fan", 7)])])                                # no time: as before the timers

    def test_off_now_and_on_again_at_13_to_23_is_a_time(self):
        # "turn it off now and turn it on again at 18" used to switch the stove ON now, at 18 degrees
        morning = NOW.replace(hour=7)
        for text in ("Turn it off now and turn it on again at 18", "Turn off the stove. Turn it on again at 18.",
                     "Turn off the stove and on again at 18", "Turn off the stove and turn it on at 18"):
            self.assertEqual(voice.parse(text, 21.0, morning)[0], [("off", None)] + at("on", 0, "18:00"), text)
        self.assertEqual(voice.parse("Turn off the stove and turn it back on at 21", 21.0, morning)[0],
                         [("off", None)] + at("on", 0, "21:00"))
        self.assertEqual(voice.parse("Switch it off and on again at 20", 21.0, morning)[0],
                         [("off", None)] + at("on", 0, "20:00"))
        self.check([("Turn off the stove and turn it on at 18", [("off", None)] + at("on", 1, "18:00")),
                    ("Please turn it on at 21", [("setpoint", 21.0), ("on", None)]),       # alone: 21 °C, as always
                    ("Turn the stove on and set it at 22", [("setpoint", 22.0), ("on", None)])])
        self.refused("On again at 18")              # "on again" only after "and"/"then" (never 18 degrees)

    def test_settings_said_after_an_on_timer_go_with_it(self):
        self.check([
            ("Turn off the stove and turn it on at 6:30 with 22 degrees and fan auto",
             [("off", None)] + at("on", 1, "06:30", setpoint=22.0, fan=7)),
            ("Turn off the stove and turn it on at 6:30 with 22 degrees and power 4",
             [("off", None)] + at("on", 1, "06:30", setpoint=22.0, power=4)),
            ("Turn the stove off and turn it on at 7 at power 3 and fan auto",
             [("off", None)] + at("on", 1, "07:00", power=3, fan=7)),
            ("Set the fan to 3, turn off the stove and turn it on at 7", [("fan", 3), ("off", None)] + at("on", 1, "07:00")),
            # settings said after the on timer go with it, never now
            ("Turn off the stove and turn it on at 7 with 22 degrees, and set the fan to 3",
             [("off", None)] + at("on", 1, "07:00", setpoint=22.0, fan=3)),
            ("Turn off the stove and on at 7 and 22 degrees", [("off", None)] + at("on", 1, "07:00", setpoint=22.0)),
        ])

    def test_two_sentences_after_a_number(self):
        # "power 3. 22 degrees." is two sentences (but "21. 5 degrees" stays 21, as always)
        self.check([
            ("Set the fan to 3. 22 degrees.", [("setpoint", 22.0), ("fan", 3)]),
            ("Power 3. 22 degrees.", [("setpoint", 22.0), ("power", 3)]),
            ("Turn it on at 6:30 at power 3. 22 degrees.", at("on", 1, "06:30", power=3, setpoint=22.0)),
            ("Power 3. 2 degrees warmer.", [("power", 3)]),                   # no time: as before the timers
            ("Set it to 21. 5 degrees.", [("setpoint", 21.0)]),
        ])
        self.refused("Turn it on at 6. 30.")

    def test_a_switch_said_is_never_dropped(self):
        # with a time, a switch is never dropped
        self.check([("Turn on the stove with fan auto in 2 hours",
                     [("timer", {"action": "on", "in": 120, "fan": 7})])])
        self.refused("Turn on the stove at full power at 7", "Turn off the stove with fan 0 at 11")
        # without a time, these sentences give what they gave before the timers (the fan or the power)
        self.check([("Turn on the stove with fan auto", [("fan", 7)]),
                    ("Turn on the stove at full power", [("power", 5)]),
                    ("Fire up the stove with power 3", [("power", 3)]),
                    ("Turn off the stove with fan 0", [("fan", 0)])])
        self.check([("Turn on at 6:30 with fan auto", at("on", 1, "06:30", fan=7)),     # a timer: it keeps its switch
                    ("Turn it on with fan auto at 7", at("on", 1, "07:00", fan=7)),
                    ("turn on the fan", [("fan", 7)]), ("turn off the fan", [("fan", 0)]), ("start the fan", [("fan", 7)]),
                    ("put the fire on maximum", [("power", 5)]), ("Turn the stove on with the fire at 3", [("power", 3), ("on", None)])])

    def test_an_hour_and_some_minutes(self):
        self.check([("Turn off the stove in an hour and 15 minutes", off_in(75)),
                    ("Turn it off in an hour and ten minutes", off_in(70)),
                    ("Turn the stove on for an hour and 15 minutes", [("on", None)] + off_in(75)),
                    ("turn off in half an hour", off_in(30))])

    def test_vague_times_do_nothing(self):
        self.refused("Turn off the stove at some point", "Could you please turn on at some point.",
                     "Start the stove at some point then extinguish the fire at 12 noon.", "Turn it on at the usual time",
                     "Turn off the stove at the usual time", "Turn on the stove at the same time as yesterday",
                     "Turn it on twenty to seven", "Turn the stove on ten to seven", "Turn the stove on to 22 by 7",
                     "Turn it on for a bit", "Turn on at seven and a half", "Turn it on at 7.5", "Turn off at 10.5",
                     "Switch off at 10 and a half", "set it at 7.5", "turn the heat up by 2", now=NOW.replace(hour=7))
        self.check([("turn it on at 21.5", [("setpoint", 21.5), ("on", None)]), ("turn it on at once", [("on", None)])])

    def test_set_a_timer_for_some_time_never_switches_now(self):
        # "set a timer to turn off ... for 2 hours" used to switch off now and relight in 2 hours
        for h in (7, 21):
            self.refused("Set a timer to turn off the stove for 2 hours", "Set a timer to turn the stove off for 30 minutes",
                         "Start a timer to switch off the stove for an hour", "Set the timer to turn on the stove for 2 hours",
                         "Set a timer to turn off the stove for 2 hours from now", now=NOW.replace(hour=h))
        self.check([("set a timer for 2 hours to turn off", off_in(120)), ("set a timer to turn off in 2 hours", off_in(120))])

    def test_more_questions_with_a_time(self):
        # a question never sets, moves or cancels a timer
        for h in (7, 21):
            for text in ("Will it come on at 7?", "Will the stove come on at 7?", "Will it start at 7?",
                         "Will it light at 6:30?", "Will it shut off at 11?", "Will the stove stop at 11?",
                         "Is the stove set to turn on at 7?", "Is it set to turn off at 11?", "Is it scheduled to turn on at 7?",
                         "Is the stove supposed to turn on at 7?", "At 7, will it turn on?",
                         "Tomorrow at 7, will the stove turn on?", "In 2 hours, will it turn off?",
                         "At 7, is it going to turn on?", "Is the timer set?", "Are the timers set?"):
                self.assertEqual(voice.parse(text, 21.0, NOW.replace(hour=h)), ([], "timer"), (text, h))
            for text in ("At 11, did it turn off?", "At 7 did the stove turn on?",
                         "So did the stove turn on at 6?", "But did it turn off at 11?"):
                self.assertEqual(voice.parse(text, 21.0, NOW.replace(hour=h)), ([], True), (text, h))
            self.refused("How do I turn it off at 11?", "What if I turn it off at 11?", "At 6, cancel turning it on",
                         "Tomorrow at 7, skip turning on", "At 7, forget turning on",
                         # other questions: nothing ("the stove turns on at 7?": a command, or a question?)
                         "Are you going to turn it on at 7?", "Do you know if the stove turns on at 7?",
                         "The stove turns on at 7?", "At 11, why did it turn off?", "Have it turn on at 7",
                         now=NOW.replace(hour=h))
        self.check([("Can you turn it on at 7?", at("on", 1, "07:00")), ("Will you turn it off at 11?", at("off", 0, "23:00")),
                    ("Turn on? Yes", [("on", None)])])
        self.assertEqual(timers("How long until the pellets run out?"), ([], True))           # the state, with the pellets
        self.assertEqual(timers("How long before it runs out of pellets?"), ([], True))
        self.assertEqual(timers("How long until it goes out?"), ([], "timer"))

    def test_a_cancel_said_with_not_cancels_nothing(self):
        self.refused("Don't cancel the timer", "Do not delete the timers", "I don't want to cancel the timer",
                     "Please don't cancel the off timer", "Don't delete the on timer", "Don't turn off the timer",
                     "Never stop the timer", "Don't forget the timer", "Turn off the stove not the timer",
                     "Turn off the stove keep the timer")
        self.check([("Cancel the stove timer", [("cancel", "all")]), ("Don't turn it off", [("cancel", "off")])])

    def test_a_cancel_that_names_the_switch_with_another_ending_does_nothing(self):
        self.refused("Cancel the timer that starts the stove", "Turn off the timer that lights the stove",
                     "Cancel the timer that stops the stove", "Cancel the starting timer", "Cancel the lighting timer",
                     "Delete the timer which starts it", "Cancel the timer that ignites the stove",
                     "Cancel the timer that shuts it", "Cancel the timer that kills the stove")
        self.check([("Cancel the timer that turns the stove on", [("cancel", "on")]), ("Kill the timer", [("cancel", "all")])])

    def test_an_off_timer_and_then_an_earlier_on_timer_do_nothing(self):
        # "off at 11 and back on at 10" would light the stove at 22:00 and switch it off at 23:00
        self.refused("Turn off at 11 and back on at 10")
        self.refused("Turn it off at 11 and on at 9", now=NOW.replace(hour=20))
        self.refused("Switch off at 11 and on at 8", now=NOW.replace(hour=19))
        self.check([("Turn off at 11 and on at 7", at("on", 1, "07:00") + at("off", 0, "23:00")),
                    ("Turn it off at 11 and on at 9", at("on", 1, "09:00") + at("off", 0, "23:00"))])

    def test_the_same_day_said_twice(self):
        self.check([("Turn on tomorrow at 7 in the morning", at("on", 1, "07:00")),
                    ("Turn it on at 7 in the morning tomorrow", at("on", 1, "07:00")),
                    ("Turn on tomorrow at 7 in the evening", at("on", 1, "19:00"))])
        self.refused("Turn on tomorrow morning at 7 in the evening", "Turn on tonight at 7 in the morning")

    def test_a_refusal_names_each_part_once(self):
        try:
            timers("Turn it off. At 23.")
        except voice.NotUnderstood as e:
            self.assertEqual(str(e), "turn it off, at 23")
        else:
            self.fail("not refused")


class Whitelist(unittest.TestCase):
    """A sentence with a time is acted on only when every word is understood (else nothing is done)."""
    def check(self, cases, now=NOW, wants=False):
        for text, commands in cases:
            self.assertEqual(voice.parse(text, 21.0, now), (commands, wants), text)

    def refused(self, *texts, now=NOW):
        for text in texts:
            with self.assertRaises(voice.NotUnderstood, msg=text):
                voice.parse(text, 21.0, now)

    def test_without_a_time_as_before_the_timers(self):
        # the parser from before the timers (12b452d) gives the answer, word for word
        for text in ("Please turn it on at 21", "put it at 22", "turn on at 18", "Turn off the stove fan",
                     "Turn on the stove fan", "Turn on the stove and turn off the stove fan",
                     "Set it to 21. 5 degrees please.", "Turn on the stove with the temperature at 21",
                     "turn on and banana", "fan 2, no fan 4", "start at power 3", "set the fan at 3",
                     "turn it on at 22 degrees", "turn the heat down", "how is the stove"):
            self.assertFalse(voice._timed(voice._words(text)), text)
            try:
                old = voice_plain.parse(text, 21.0)
            except voice_plain.NotUnderstood as e:
                with self.assertRaises(voice.NotUnderstood, msg=text) as new:
                    voice.parse(text, 21.0, NOW)
                self.assertEqual(str(new.exception), str(e))
            else:
                self.assertEqual(voice.parse(text, 21.0, NOW), old, text)
        self.check([("Turn off the stove fan", [("fan", 0)]),
                    ("Set it to 21. 5 degrees please.", [("setpoint", 21.0)])])

    def test_what_says_a_time(self):
        for text in ("turn on at 6:30", "turn on at 6 pm", "on at 7 am", "turn on at noon", "off at midnight",
                     "turn on at 7 o'clock", "turn off in 2", "turn on for an hour", "on for half", "off in a few",
                     "turn off after 2 hours", "turn on in 30 min", "turn off 2 h", "turn on tomorrow",
                     "turn on this morning", "turn off tonight", "turn on on monday", "turn on at the weekend",
                     "turn off later", "turn on soon", "keep it on until 7", "on till 7", "warm by 7",
                     "turn on before 7", "turn on around 7", "on at half past 6", "on at quarter to 7", "on ten to 7",
                     "on five past 7", "turn on when it is cold", "what time is it", "how long has it been on",
                     "turn on once I am home", "turn on as soon as I am home", "set a timer", "set an alarm",
                     "a countdown", "remind me", "schedule it", "program the stove", "the wake up one", "cancel",
                     "delete it", "remove it", "clear it", "skip it", "undo", "abort", "don't turn it off",
                     "do not turn it on", "never", "turn it on again", "turn it back on", "restart it",
                     "relight it", "turn it on at 7", "turn off at 23", "turn it on at 19. 22 degrees",
                     "will it turn off", "is the stove going to turn off", "power 3. 22 degrees", "at 21"):
            self.assertTrue(voice._timed(voice._words(text)), text)

    def test_every_word_must_be_understood(self):
        self.check([("turn off in 2 hours", off_in(120)), ("Turn off the stove in 2 hours, thanks Siri.", off_in(120)),
                    ("Hey Siri, can you please turn off in 2 hours, thanks", off_in(120))])
        self.refused("turn off in 2 hours banana", "turn banana off in 2 hours", "turn off in 2 lovely hours",
                     "turn off in 2 hours and banana", "banana. Turn off in 2 hours.", "turn off the fan in 2 hours",
                     "turn off in 2 hours with fan 0", "turn off in 2 hours please now")

    def test_parts_and_separators(self):
        both = at("on", 1, "07:00") + at("off", 0, "23:00")
        for sep in (" and ", " and then ", " then ", ", and ", ", then ", ". ", "! ", "; ", ", "):
            self.check([(f"Turn off at 11{sep}turn on at 7", both)])
        self.check([("Turn off at 11 and on at 7", both), ("Turn off at 11, then on at 7", both)])
        self.refused("Turn off at 11, on at 7", "Turn off at 11. On at 7.", "On at 7")   # only after and/then

    def test_switch_verbs(self):
        for verb in ("turn on", "switch on", "turn it on", "turn the stove on", "switch the stove on", "start",
                     "start the stove", "start it up", "light the stove", "light the fire", "ignite the stove",
                     "fire up the stove", "turn my stove on", "put it on", "turn on the fire"):
            self.check([(f"{verb} at 7", at("on", 1, "07:00"))])
        for verb in ("turn off", "switch it off", "turn the stove off", "shut down the stove", "shut it down",
                     "shut it off", "stop the stove", "stop", "put out the fire", "put the fire out",
                     "extinguish the fire", "power down the stove", "turn the fire off"):
            self.check([(f"{verb} at 11", at("off", 0, "23:00"))])
        self.refused("turn on the fan in 2 hours", "start the fan at 7:00", "turn the heating on at 7",
                     "kill the stove at 11", "turn on fan auto at 7")

    def test_durations(self):
        for said, minutes in (("90 minutes", 90), ("ninety minutes", 90), ("1 minute", 1), ("2 hours", 120),
                              ("2 h", 120), ("2h", 120), ("1.5 hours", 90), ("an hour", 60), ("half an hour", 30),
                              ("an hour and a half", 90), ("2 and a half hours", 150), ("2 hours and a half", 150),
                              ("2 hours and 30 minutes", 150), ("2 hours 30 minutes", 150),
                              ("an hour and 15 minutes", 75), ("a quarter of an hour", 15),
                              ("three quarters of an hour", 45), ("a couple of hours", 120), ("1440 minutes", 1440),
                              ("24 hours", 1440)):
            self.check([(f"turn off in {said}", off_in(minutes)), (f"turn off after {said}", off_in(minutes))])
        self.refused("turn off in 25 hours", "turn off in 0 minutes", "turn off in 1.5 minutes", "turn off in 10",
                     "turn off in a few minutes", "turn off in a bit", "turn off in 8 days")

    def test_clock_times(self):
        for said, day, hhmm in (("7", 1, "07:00"), ("6:30", 1, "06:30"), ("6.30", 1, "06:30"),
                                ("1830", 1, "18:30"), ("0630", 1, "06:30"), ("7 o'clock", 1, "07:00"),
                                ("7 pm", 1, "19:00"), ("7pm", 1, "19:00"), ("7 p.m.", 1, "19:00"),
                                ("6:30 pm", 1, "18:30"), ("noon", 1, "12:00"), ("midnight", 1, "00:00"),
                                ("half past 6", 1, "06:30"), ("quarter past 6", 1, "06:15"),
                                ("a quarter to 7", 1, "06:45"), ("ten past 6", 1, "06:10"),
                                ("twenty five to 7", 1, "06:35"), ("six oh five", 1, "06:05"),
                                ("six thirty", 1, "06:30"), ("11", 0, "23:00"), ("10:30", 0, "22:30"),
                                ("0:30", 1, "00:30"), ("12", 1, "00:00"), ("about 7", 1, "07:00")):
            self.check([(f"turn on at {said}", at("on", day, hhmm))])
        self.refused("turn off at 25", "turn on at 25 for 2 hours", "turn on at 13 pm", "turn on at 7.5",
                     "turn on at 7ish", "turn on at like 7", "turn on at 3 past 7", "turn on at 2460")

    def test_days(self):
        self.check([("turn on tomorrow at 7", at("on", 1, "07:00")), ("turn on at 7 tomorrow", at("on", 1, "07:00")),
                    ("turn off tonight at 11", at("off", 0, "23:00")),
                    ("turn off at 11 tonight", at("off", 0, "23:00")),
                    ("turn on tomorrow morning at 7", at("on", 1, "07:00")),
                    ("turn on tomorrow evening at 8", at("on", 1, "20:00")),
                    ("turn off this evening at 11", at("off", 0, "23:00")),
                    ("turn on at 7 in the morning", at("on", 1, "07:00")),
                    ("turn off at 11 at night", at("off", 0, "23:00")), ("turn off today at 11", at("off", 0, "23:00")),
                    ("turn on tomorrow at 7 in the morning", at("on", 1, "07:00"))])
        self.refused("turn off tonight", "turn on tomorrow morning", "turn on today", "turn on on monday at 7",
                     "turn on tomorrow at 7 tonight")
        self.assertEqual(answer("Turn on this morning at 7"),
                         "Sorry, “turn on this morning at 7”: that time has passed. Nothing was changed.")

    def test_now_and_for_the_night(self):
        self.check([("cancel the timer and turn it off now", [("cancel", "all"), ("off", None)]),
                    ("cancel the timer and turn it on right now", [("cancel", "all"), ("on", None)]),
                    ("turn it off for the night", [("off", None)]),
                    ("Cancel the timer. Turn off for the day.", [("cancel", "all"), ("off", None)])])
        self.refused("turn it off now at 11", "turn it on for the night", "turn it off for the night at 11")

    def test_settings_with_a_switch(self):
        for said, setting in (("with 22 degrees", {"setpoint": 22.0}), ("at 22 degrees", {"setpoint": 22.0}),
                              ("with 22", {"setpoint": 22.0}), ("with 22.5°", {"setpoint": 22.5}),
                              ("with the temperature at 22", {"setpoint": 22.0}),
                              ("with the temperature set at 22", {"setpoint": 22.0}),
                              ("with the temperature set to 22 degrees", {"setpoint": 22.0}),
                              ("with power 3", {"power": 3}), ("at power 3", {"power": 3}),
                              ("at level 3", {"power": 3}), ("with the power at 3", {"power": 3}),
                              ("with the fire at 3", {"power": 3}), ("level 3", {"power": 3}),
                              ("with fan auto", {"fan": 7}), ("with fan 3", {"fan": 3}),
                              ("with the fan on auto", {"fan": 7}), ("with fan high", {"fan": 6}),
                              ("with 22 degrees at power 3", {"setpoint": 22.0, "power": 3})):
            self.check([(f"turn on at 7 {said}", at("on", 1, "07:00", **setting)),
                        (f"turn on {said} at 7", at("on", 1, "07:00", **setting))])
        self.check([("turn on with 22 degrees for 2 hours", [("setpoint", 22.0), ("on", None)] + off_in(120)),
                    ("turn on at 7 and fan auto", at("on", 1, "07:00", fan=7))])      # (a part of its own)
        self.refused("turn off at 11 with fan 3", "turn off at 11 with 22 degrees", "turn on at 7 with 3",
                     "turn on at 7 with power 2.5", "turn on at 7 with the thermostat at 22", "turn on at 7 on maximum")

    def test_setting_parts(self):
        for said, commands in (("set it to 22", [("setpoint", 22.0)]),
                               ("set the temperature to 22 degrees", [("setpoint", 22.0)]),
                               ("22 degrees", [("setpoint", 22.0)]), ("temperature 22", [("setpoint", 22.0)]),
                               ("make it 22", [("setpoint", 22.0)]), ("power 3", [("power", 3)]),
                               ("level 3", [("power", 3)]), ("fan 3", [("fan", 3)]), ("fan auto", [("fan", 7)]),
                               ("set the fan to 3", [("fan", 3)]), ("set the power to 3", [("power", 3)])):
            self.check([(f"{said} and turn off in 2 hours", commands + off_in(120))])
        self.refused("two degrees warmer and turn off in 2 hours", "set it to 22 in an hour", "fan auto at 7")

    def test_cancels(self):
        for said, kind in (("cancel the timer", "all"), ("cancel the timers", "all"), ("cancel all timers", "all"),
                           ("cancel both timers", "all"), ("delete the timer", "all"), ("remove the timers", "all"),
                           ("clear the timer", "all"), ("stop the timer", "all"), ("turn off the timer", "all"),
                           ("turn the timer off", "all"), ("cancel the stove timer", "all"),
                           ("cancel the on timer", "on"), ("cancel the off timer", "off"),
                           ("turn the on timer off", "on"), ("cancel the timer to turn it on", "on"),
                           ("cancel the timer to switch the stove off", "off"),
                           ("cancel the timer that turns the stove on", "on"),
                           ("delete the timer which switches it off", "off"),
                           ("cancel the timer for turning off", "off"), ("don't turn it off", "off"),
                           ("do not turn on the stove", "on")):
            self.check([(said, [("cancel", kind)])])
        self.check([("cancel the on timer and cancel the off timer", [("cancel", "all")])])
        self.refused("Cancel the on timer but keep the off timer", "Cancel the wake up timer", "cancel turning on",
                     "cancel the on timer to turn it off", "cancel", "cancel that", "cancel the 7 o'clock timer",
                     "don't cancel the timer", "cancel the timer that starts the stove", "don't turn it off at 11",
                     "don't turn it on and turn it on at 7", "don't turn it off. Turn it off.")

    def test_questions(self):
        for text in ("is there a timer", "is there an off timer?", "are there any timers", "is the timer set",
                     "is a timer set", "are the timers set", "when does the stove turn off", "when will it switch on",
                     "what time does it switch on", "when is the timer", "what timers are set", "what is the timer",
                     "how long until it turns off", "how long until the stove goes out", "will it turn on at 7",
                     "will my stove come on at 7", "is the stove going to turn off", "is it set to turn off at 11",
                     "At 7, will it turn on?", "will it be on at 6"):
            self.check([(text, [])], wants="timer")
        for text in ("did it turn off at 11", "was the stove on at 6", "how long has the stove been on",
                     "How long will the pellets last?", "how is the stove and when does it turn off"):
            self.check([(text, [])], wants=True)
        self.refused("Will the heating come on at 7", "Is the living room stove going to turn on at 7",
                     "Should I turn it off at 11", "when it is cold turn it on", "is there a timer and turn it off",
                     "what time is it")

    def test_a_question_mark_after_a_command(self):
        # "turn it on at 7?": a command or a question? Nothing, unless it is a request ("can you ...?")
        self.refused("Turn it on at 7?", "Set it to 22 and turn it on at 7?")
        self.check([("Can you turn it on at 7?", at("on", 1, "07:00")),
                    ("Please turn it off in 2 hours?", off_in(120))])

    def test_one_timer_takes_the_settings_of_an_on(self):            # (a)
        self.check([("turn on at 7 with 22 degrees and fan auto", at("on", 1, "07:00", setpoint=22.0, fan=7))])
        self.refused("turn off at 11 and fan auto")             # (after an off timer: now, or later?)

    def test_for_switches_now_and_back_later(self):                   # (b)
        self.check([("turn on for 2 hours", [("on", None)] + off_in(120)),
                    ("turn off for an hour", [("off", None), ("timer", {"action": "on", "in": 60})]),
                    ("turn on now for 2 hours", [("on", None)] + off_in(120)),
                    ("keep it on for 2 hours", [("on", None)] + off_in(120)),
                    ("turn on at 6:30 for 2 hours", at("on", 1, "06:30", **{"for": 120})),
                    ("turn off at 11 for 8 hours", at("off", 0, "23:00", **{"for": 480}))])
        self.refused("cancel the timer and keep it on", "keep it on at 7", "turn on for 2 hours and set it to 22")

    def test_a_switch_now_and_a_timer_the_other_way(self):            # (c)
        self.check([("turn off now and on at 7", [("off", None)] + at("on", 1, "07:00")),
                    ("Turn the stove off. At 6:30, turn it on.", [("off", None)] + at("on", 1, "06:30")),
                    ("turn off the stove and turn it back on at 6:30", [("off", None)] + at("on", 1, "06:30")),
                    ("turn on with 22 degrees and off in 2 hours", [("setpoint", 22.0), ("on", None)] + off_in(120))])
        self.refused("turn off at 11 and keep it off", "turn on at 7 and turn it off", "turn on and turn it on at 7",
                     "turn on at 7 and turn it off now", "turn on and off now and on at 7")

    def test_two_timers(self):                                        # (d)
        self.check([("turn off at 11 and on at 7", at("on", 1, "07:00") + at("off", 0, "23:00")),
                    ("switch on at 6:30 and turn off at 8:30", at("on", 1, "06:30") + at("off", 1, "08:30")),
                    ("Switch it off at 8:30 am and turn it on at 6:30 am",
                     at("on", 1, "06:30") + at("off", 1, "08:30")),
                    ("Turn off the stove in 2 hours and turn it on in 30 minutes",
                     [("timer", {"action": "on", "in": 30})] + off_in(120)),
                    ("Turn it off at 23:00 and on at 22:00", at("on", 0, "22:00") + at("off", 0, "23:00"))])
        self.refused("turn off at 11 pm and on at 11 pm",            # the same minute
                     "turn off at 11 and back on at 10",            # "back on" before the off
                     "turn on at 7 and off at 11",                  # the on said first comes after the off
                     "turn off at 11 and turn off at 7")
        self.refused("Turn it off at 11 and on at 9", now=NOW.replace(hour=20))     # on at 21:00: a 12-hour guess

    def test_settings_now_and_an_off_timer(self):                     # (e)
        self.check([("set it to 22 and turn off in 2 hours", [("setpoint", 22.0)] + off_in(120)),
                    ("fan 3 and power 2, then turn off at 11", [("power", 2), ("fan", 3)] + at("off", 0, "23:00"))])
        self.refused("turn off in 2 hours and set it to 22")

    def test_settings_with_an_on_timer(self):                         # (f)
        self.check([("turn on at 6:30 and set the temperature to 22", at("on", 1, "06:30", setpoint=22.0)),
                    ("set the temperature to 22 and turn on at 6:30", at("on", 1, "06:30", setpoint=22.0)),
                    ("fan auto. Turn on at 6:30. 22 degrees.", at("on", 1, "06:30", setpoint=22.0, fan=7))])

    def test_cancels_and_a_timer(self):                               # (g)
        self.check([("cancel the off timer and turn off at midnight", [("cancel", "off")] + at("off", 1, "00:00")),
                    ("cancel the timers and turn on at 7 am with 22 degrees",
                     [("cancel", "all")] + at("on", 1, "07:00", setpoint=22.0)),
                    ("cancel the timer and turn off", [("cancel", "all"), ("off", None)])])

    def test_questions_alone(self):                                   # (h)
        self.check([("is there a timer and when does it turn off", [])], wants="timer")
        self.refused("is there a timer, turn off in 2 hours")

    def test_at_13_to_23_alone_on_an_on_timer(self):
        # "turn it on at 21" was always 21 °C: with a time word elsewhere it is a time only when
        # something else makes it one
        self.refused("Good night, turn it on at 21", "Good morning, start the stove at 18 with fan auto")
        self.check([("cancel the timer and turn it on at 21", [("cancel", "all")] + at("on", 1, "21:00")),
                    ("turn on at 21 for 2 hours", at("on", 1, "21:00", **{"for": 120})),
                    ("turn off now and on again at 18", [("off", None)] + at("on", 1, "18:00")),
                    ("turn it on at 19. 22 degrees.", at("on", 1, "19:00", setpoint=22.0))])

    def test_a_time_the_old_parser_would_take_for_degrees(self):
        # "at 13 30" is 13:30, never 13 °C and on now; "to 21 at 18", "at the end": not done now
        self.check([("turn it on at thirteen thirty", at("on", 1, "13:30")),
                    ("turn on at 18 15", at("on", 1, "18:15")),
                    ("switch on the stove at 19 45", at("on", 1, "19:45"))])
        self.refused("turn on to 21 at 18", "turn on the stove at the end of the film",
                     "turn off the stove at the end of the movie")
        for text in ("Turn it on at 21 and set the fan to 3", "turn on at the lowest power",
                     "set the fan at the maximum"):
            self.assertFalse(voice._timed(voice._words(text)), text)

    def test_the_fifth_review(self):
        # each of these used to switch or set something now, or set a timer at a time not meant
        for h in (0, 7, 12, 21, 23):
            self.refused(
                "Start the stove on low power at 4", "Turn on the stove on minimum power at 5",
                "Turn it on at the lowest level at 4", "Turn off the stove by nightfall", "Turn the stove on by sundown",
                "Turn on the stove around dinnertime", "Turn on the stove now and turn it off by lunchtime",
                "Turn on the stove on Christmas Eve", "Turn on the stove at 19 sharp", "Turn on the stove at 20 on the dot",
                "Turn on the stove at 18 latest", "Turn on the stove close to 7", "Switch it off close to 11",
                "Turn down the temperature at 10", "Turn up the temperature at 6", "Lower the power at 5",
                "Turn the stove on with high fan at 6", "Turn off the fan at 11", "I'll be home at 19, turn it on",
                "Turn on the stove, I'm back at 18", "We get back at 20. Turn on the stove.", "At 21 turn it on.",
                "Cancel the timer and set it to 7", "Turn on at 7 with 5",
                # one 12-hour time and one with am/pm, a day or noon: both must say it
                "Turn on the stove at 7 and off at 10 in the morning", "Turn on at 6:30 and off at 9 tomorrow morning",
                "Turn it on at 6 and off at 8 tomorrow", "Turn on at 7 and off at 9 pm", "Turn it off at 11 and on at 7 am",
                "Turn the stove on tomorrow at 4", now=NOW.replace(hour=h, minute=50 if h == 23 else 0))
        late = NOW.replace(hour=0, minute=30)                   # after midnight: which "tomorrow"?
        self.refused("Turn on the stove tomorrow at 7", "Turn off now and back on tomorrow at 7", now=late)
        self.check([("Turn on the stove today at 7", at("on", 0, "07:00")),
                    ("Turn on the stove at 7 in the morning", at("on", 0, "07:00"))], now=late)
        self.check([("Turn on at 07:00", at("on", 1, "07:00")), ("Turn on at 06:30", at("on", 1, "06:30")),
                    ("Turn on at ten to 12 pm", at("on", 1, "11:50")), ("Turn off at ten to 12 am", at("off", 0, "23:50")),
                    ("Turn on at 7 am and off at 10 am", at("on", 1, "07:00") + at("off", 1, "10:00")),
                    ("Turn on at 6:30 with 22", at("on", 0, "18:30", setpoint=22.0)),
                    ("Turn the stove on tomorrow at 4 pm", at("on", 1, "16:00"))], now=NOW.replace(hour=12))
        with self.assertRaises(voice.NotUnderstood) as e:
            voice.parse("Turn on at 7 and off at 9 pm", 21.0, NOW)
        self.assertEqual(e.exception.why, "say am or pm (or the day) with both times")
        for text in ("set the power at 4", "set the fan at 3", "Turn it on at 21 and set the fan to 3"):
            self.assertFalse(voice._timed(voice._words(text)), text)

    def test_a_number_split_by_a_full_stop(self):
        self.refused("Set the target to 22. 5 degrees and turn off in 2 hours.", "Turn on the stove at 21. 5 degrees.")
        self.check([("Power 3. 22 degrees.", [("setpoint", 22.0), ("power", 3)])])

    def test_the_recheck_sentences(self):
        # each of these used to switch the stove now, set the wrong timer or the wrong setting
        for text in ("Set an alarm to turn off the stove for 2 hours",
                     "Set a countdown to turn off the stove for 2 hours",
                     "Set a reminder to turn off the stove for 2 hours", "Schedule the stove to turn off for 2 hours",
                     "Turn off the stove and restart it at 18", "Cancel the on timer but keep the off timer",
                     "Cancel the wake up timer", "Set a timer to turn off the stove for 2 hours"):
            for h in (7, 21):
                self.refused(text, now=NOW.replace(hour=h))
        self.check([("Turn on the stove with the temperature set at 22 and turn it off in 2 hours",
                     [("setpoint", 22.0), ("on", None)] + off_in(120)),
                    ("Could you please turn on the stove and switch it off in an hour?", [("on", None)] + off_in(60)),
                    ("Set it to 21. 5 degrees please.", [("setpoint", 21.0)]),
                    ("Turn off the stove fan", [("fan", 0)])])
        self.check([("Will my stove turn on at 7", [])], wants="timer")

    def test_the_hint_and_the_reasons(self):
        self.assertEqual(answer("turn off in 2 hours banana"),
                         "Sorry, I did not understand “turn off in 2 hours banana”. Nothing was changed. "
                         + TIMER_HINT)
        self.assertEqual(answer("turn on and banana"),
                         "Sorry, I did not understand “banana”. Nothing was changed. " + PLAIN_HINT)
        self.assertIn(": on and off at the same minute.", answer("turn off at 11 pm and on at 11 pm"))
        self.assertIn(": the stove would be switched on first, and then off.",
                      answer("turn off at 11 and back on at 10"))
        self.assertIn(": that time has passed.", answer("turn on tonight at 7"))


@unittest.skipUnless(hasattr(time, "tzset") and os.path.exists("/usr/share/zoneinfo/Europe/Berlin"),
                     "needs time.tzset and the Europe/Berlin zone")
class DaylightSaving(unittest.TestCase):
    """Timers that do not fit together, on the nights the clocks change (as the hub counts the minutes)."""
    def setUp(self):
        self.old_tz = os.environ.get("TZ")
        os.environ["TZ"] = "Europe/Berlin"
        time.tzset()

    def tearDown(self):
        if self.old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self.old_tz
        time.tzset()

    def refused(self, now, *texts):
        for text in texts:
            with self.assertRaises(voice.NotUnderstood, msg=text):
                voice.parse(text, 21.0, now)

    def test_spring(self):
        self.refused(dt.datetime(2027, 3, 27, 23, 0), "Turn on the stove in 7 hours and off at 7")    # the same minute
        self.refused(dt.datetime(2027, 3, 28, 1, 30), "Turn it on in 4 hours and off at 6 am",
                     "Switch on the stove in 90 minutes, then off in 45 minutes.")
        self.assertEqual(voice.parse("Turn off in 2 hours and on at 7", 21.0, dt.datetime(2027, 3, 28, 1, 30))[0],
                         [("timer", {"action": "on", "at": "2027-03-28T07:00"}), ("timer", {"action": "off", "in": 120})])

    def test_autumn(self):
        self.refused(dt.datetime(2026, 10, 25, 1, 30), "Turn on the stove at 3 and off in 2 hours",
                     "Could you please switch on at 6 am, then off in five hours please")
        self.refused(dt.datetime(2026, 10, 24, 23, 0), "Please, turn the stove off in eight hours. On at 6am, please.")
        self.assertEqual(voice.parse("Turn on the stove in 7 hours and off at 6", 21.0, dt.datetime(2026, 10, 24, 23, 0))[0],
                         [("timer", {"action": "on", "in": 420}), ("timer", {"action": "off", "at": "2026-10-25T06:00"})])


if __name__ == "__main__":
    unittest.main()
