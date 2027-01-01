"""Read and move GO!'s visible playback control in seconds.

The loan player's chapter buttons seek by offset in this same timeline.
Neither Cast elapsed time nor a chapter number is needed for restore.
"""

import asyncio
import sys

PLAY = 'button[aria-label="Afspil"]:visible'
PAUSE = 'button[aria-label="Pause"]:visible'
_SLIDER = 'input[type="range"][aria-label="Tidsskyder"]:visible'
# GO! may take this long to change its button after a press.
ALLOWANCE = 2.5


class Rest:
    """A paused story after GO!'s player has closed or taken another book. It only knows its place."""
    url = "rest"

    def __init__(self, position, duration):
        self.position, self.duration = position, duration

    @staticmethod
    def is_closed():
        return False


def same_duration(a, b):
    # Allow small manifest corrections while protecting against a different recording.
    return abs(a - b) <= min(5, max(1, b * .001))


async def look(page):
    """What GO!'s visible Danish controls show: the label of the Play or Pause button, and the place.

    They are under the player's open shadow root. Take both in one step: Firefox can be busy
    for a second in between, most of all as a story begins. Then it only answers later.
    """
    # The browser rounds .value to 1/1000 of the duration on this slider.
    # aria-valuenow reports the actual playback time, even on a long book.
    # A loan can already have a duration before GO! loads its own position.
    # Wait until the player enables its transport before accepting that time.
    label, point = await page.locator(f"{PLAY}, {PAUSE}, {_SLIDER}").evaluate_all("""controls => {
        const button = controls.find(el => el.localName === "button");
        const sliders = controls.filter(el => el.localName === "input"), el = sliders[0];
        const transport = el?.getRootNode().querySelector(
            'button[aria-label="Afspil"], button[aria-label="Pause"]');
        const now = Number(el?.getAttribute("aria-valuenow")?.trim() || NaN);
        const duration = Number(el?.max);
        const known = sliders.length === 1 && !transport?.matches(':disabled, [aria-disabled="true"]')
            && Number.isFinite(duration) && duration > 0 && now >= 0 && now <= duration;
        return [button?.getAttribute("aria-label") ?? null, known ? {position: now, duration} : null];
    }""")
    return label, point or {"position": 0.0, "duration": 0.0}


async def read(page):
    if isinstance(page, Rest):
        return {"position": page.position, "duration": page.duration}
    return (await look(page))[1]


async def shows(control, wanted=True, seconds=ALLOWANCE):
    """Wait for GO! to show or hide a control.

    Count the looks and not the time. GO! then keeps its full allowance when Firefox is busy.
    """
    for _ in range(round(seconds / .025)):
        if bool(await control.count()) is wanted:
            return
        await asyncio.sleep(.025)
    from playwright.async_api import TimeoutError as BrowserTimeout
    raise BrowserTimeout("GO! did not react")


async def press_pause(page):
    if page is None or isinstance(page, Rest):
        return
    pause = page.locator(PAUSE)
    # A late Pause does no harm, so let it wait until Firefox has time for it.
    if await pause.evaluate_all("([button]) => { button?.click(); return Boolean(button); }"):
        await shows(pause, False)


async def wait_ready(page):
    """Wait for GO! to load the recording and enable its transport."""
    async with asyncio.timeout(12):
        while not (point := await read(page))["duration"]:
            await asyncio.sleep(.1)
        return point


# A native setter lets the controlled input observe the change. Remove step
# rounding just for the events, then restore it. Read back the player-reported
# time, not the value just assigned. No audio URLs or SDK internals are used.
_SEEK = """async (sliders, {duration, target}) => {
    if (sliders.length !== 1) return false;
    const el = sliders[0];
    if (Number(el.min) !== 0 || el.disabled || el.getAttribute("aria-disabled") === "true" ||
        !(Number(el.max) > 0) || Math.abs(Number(el.max) - duration) > Math.min(5, Math.max(1, duration * .001)) ||
        target > Number(el.max)) return false;
    const step = el.getAttribute("step");
    try {
        el.step = "any";
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(el, target);
        for (const name of ["input", "change"]) {
            el.dispatchEvent(new Event(name, {bubbles: true, composed: true}));
        }
        // The player may read value in a deferred handler. Avoid snapping
        // long books to the nearest 1/1000 before that handler runs.
        await new Promise(resolve => setTimeout(resolve, 300));
    } finally {
        if (step === null) el.removeAttribute("step");
        else el.setAttribute("step", step);
    }
    return true;
}"""


async def seek(page, saved, rewind=5):
    """Restore a checkpoint with context. Never click Play or confirm a dialog."""
    from playwright.async_api import Error as BrowserError
    if not isinstance(saved, dict):
        return False
    position, duration = saved.get("position"), saved.get("duration")
    if (not all(type(x) in (float, int) and 0 <= x <= sys.float_info.max
                for x in (position, duration, rewind))
            or duration == 0 or position > duration):
        return False
    target = max(0, position - rewind)
    if isinstance(page, Rest):
        if not same_duration(page.duration, duration):
            return False
        page.position = target
        return True
    try:
        # A freshly mounted player can show its transport before the time bar.
        async with asyncio.timeout(12):
            await wait_ready(page)
            await press_pause(page)
            if not await page.locator(_SLIDER).evaluate_all(
                    _SEEK, {"duration": duration, "target": target}):
                return False
            while True:
                await asyncio.sleep(.15)
                label, observed = await look(page)
                if (label != "Pause" and observed["duration"] and same_duration(observed["duration"], duration)
                        and abs(observed["position"] - target) < 1):
                    return True
    except (BrowserError, TimeoutError):
        return False
