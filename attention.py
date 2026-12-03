"""The watchers' notes to the player: one line per source in XIV Helper's attention file, which the plugin
reads at login and repeats in chat while a note stands. Wording: "<source>: <what happened> on <date> at <time>; <capture>", the moment in the form the plugin uses itself."""
import datetime, os

BASE = os.path.expanduser("~/Library/Application Support/XIV on Mac")
ATTENTION = os.path.join(BASE, "pluginConfigs", "XIVHelper", "attention.txt")


def attention_lines(existing, source, note):
    """Replace this source's line; drop it when note is None."""
    kept = [l for l in existing.splitlines() if l.strip() and not l.startswith(source + ":")]
    if note:
        kept.append(f"{source}: {note}")
    return "".join(l + "\n" for l in kept)


def set_attention(source, note, path=ATTENTION):
    """Leave a note XIV Helper shows the player; None clears this source's note. Never raises."""
    try:
        existing = ""
        if os.path.exists(path):
            with open(path) as f:
                existing = f.read()
        text = attention_lines(existing, source, note)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if text:
            fresh = path + ".new"   # swapped in whole: a write cut short must not cost the other sources their notes
            with open(fresh, "w") as f:
                f.write(text)
            os.replace(fresh, path)
        elif os.path.exists(path):
            os.remove(path)
        return True
    except OSError:
        return False


MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def kept(when):
    """A moment as XIV Helper words one in a note (its Moment.Kept): 'Dec 3 at 2:05 PM'. The date is there because a
    note is read on a later day too; the month names are spelled here so that no locale changes them."""
    return f"{MONTHS[when.month - 1]} {when.day} at {when.hour % 12 or 12}:{when.minute:02d} {'AM' if when.hour < 12 else 'PM'}"


def event_note(what, capture=None, when=None, noted=False):
    """'<what> on Dec 3 at 2:05 PM; capture <file>': the shared shape for a watcher's event. A note that tells a
    standing state takes noted=True, '<what> (noted Dec 3 at 2:05 PM)': "has waited 7 days on Dec 3" would read
    as if the waiting were that day's."""
    at = kept(when or datetime.datetime.now())
    return (f"{what} (noted {at})" if noted else f"{what} on {at}") + (f"; capture {os.path.basename(capture)}" if capture else "")
