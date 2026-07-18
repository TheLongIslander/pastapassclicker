#!/usr/bin/env python3
"""Click pastapass.com's Buy Now button at the server-advertised launch time."""

from __future__ import annotations

import json
import statistics
import subprocess
import time
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo


SERVER_TIME_URL = "https://pastapass.com/api/server-time"
EASTERN = ZoneInfo("America/New_York")
CLICK_DELIVERY_TIMEOUT_SECONDS = 3.0
CLICK_RETRY_INTERVAL_SECONDS = 0.1
QUEUE_TRANSITION_TIMEOUT_SECONDS = 12.0
FALLBACK_CLICK_AFTER_SECONDS = 3.0
CLOCK_SAMPLE_DEADLINE_SECONDS = 6.0

SAFARI_SCRIPT = r'''
on run argv
    set jsCode to item 1 of argv
    tell application "Safari"
        repeat with browserWindow in windows
            repeat with browserTab in tabs of browserWindow
                set tabUrl to URL of browserTab
                if tabUrl contains "pastapass.com" then
                    return do JavaScript jsCode in browserTab
                end if
            end repeat
        end repeat
    end tell
    error "No pastapass.com tab is open in Safari"
end run
'''

PROBE_JS = r'''
(() => {
  const state = window.__pastaPassClickerState;
  return JSON.stringify({
    url: location.href,
    title: document.title,
    hasButton: !!document.querySelector('.btn-buy'),
    disabled: document.querySelector('.btn-buy')?.disabled ?? null,
    hasQueueId: !!localStorage.getItem('pp_uid'),
    clickObserved: !!state?.clickObserved,
    clickDispatches: state?.clickDispatches ?? 0,
    fallbackClickObserved: !!state?.fallbackClickObserved,
    serverTimeInFlight: state?.serverTimeInFlight ?? 0,
    enterInFlight: state?.enterInFlight ?? 0,
    enterRequests: state?.enterRequests ?? 0,
    enterSucceeded: !!state?.enterSucceeded,
    lastEnterStatus: state?.lastEnterStatus ?? null,
    lastEnterError: state?.lastEnterError ?? null
  });
})()
'''

CLICK_JS = r'''
(() => {
  const state = window.__pastaPassClickerState || (window.__pastaPassClickerState = {
    clickObserved: false,
    clickDispatches: 0,
    fallbackClickObserved: false,
    serverTimeInFlight: 0,
    enterInFlight: 0,
    enterRequests: 0,
    enterSucceeded: false,
    lastEnterStatus: null,
    lastEnterError: null,
    fetchWrapped: false
  });

  // Observe the site's own queue requests. This lets the Python side avoid a
  // duplicate click while the official click handler is still working.
  if (!state.fetchWrapped) {
    const originalFetch = window.fetch.bind(window);
    window.fetch = async (...args) => {
      const input = args[0];
      const requestUrl = typeof input === 'string' ? input : (input?.url ?? String(input));
      const isServerTime = requestUrl.includes('/api/server-time');
      const isEnter = requestUrl.includes('/api/enter');

      if (isServerTime) state.serverTimeInFlight += 1;
      if (isEnter) {
        state.enterInFlight += 1;
        state.enterRequests += 1;
        state.lastEnterError = null;
      }

      try {
        const response = await originalFetch(...args);
        if (isEnter) {
          state.lastEnterStatus = response.status;
          state.enterSucceeded = response.ok;
        }
        return response;
      } catch (error) {
        if (isEnter) state.lastEnterError = String(error);
        throw error;
      } finally {
        if (isServerTime) state.serverTimeInFlight = Math.max(0, state.serverTimeInFlight - 1);
        if (isEnter) state.enterInFlight = Math.max(0, state.enterInFlight - 1);
      }
    };
    state.fetchWrapped = true;
  }

  if (!state.dispatchClick) {
    state.dispatchClick = (isFallback) => {
      if (!isFallback && state.clickObserved) {
        return {
          ok: true,
          eventObserved: true,
          alreadyObserved: true,
          url: location.href,
          hasQueueId: !!localStorage.getItem('pp_uid')
        };
      }
      if (isFallback && state.fallbackClickObserved) {
        return {
          ok: true,
          eventObserved: true,
          alreadyObserved: true,
          fallback: true,
          url: location.href,
          hasQueueId: !!localStorage.getItem('pp_uid')
        };
      }

      const button = document.querySelector('.btn-buy');
      if (!button) {
        return {
          ok: false,
          eventObserved: false,
          reason: 'Buy Now button not found',
          url: location.href,
          hasQueueId: !!localStorage.getItem('pp_uid')
        };
      }

      let eventObserved = false;
      const confirmClick = () => {
        eventObserved = true;
        state.clickObserved = true;
        state.clickedAt = Date.now();
        if (isFallback) state.fallbackClickObserved = true;
      };

      state.clickDispatches += 1;
      button.addEventListener('click', confirmClick, {once: true, capture: true});
      // The page updates this once per second. At the exact boundary, remove
      // the stale disabled state so the site's own handler can re-sync and run.
      button.disabled = false;
      button.click();
      if (!eventObserved) button.removeEventListener('click', confirmClick, {capture: true});

      return {
        ok: eventObserved,
        eventObserved,
        fallback: isFallback,
        clickedAt: state.clickedAt ?? null,
        clickDispatches: state.clickDispatches,
        url: location.href,
        hasQueueId: !!localStorage.getItem('pp_uid')
      };
    };
  }

  return JSON.stringify(state.dispatchClick(false));
})()
'''

FALLBACK_CLICK_JS = r'''
(() => {
  const state = window.__pastaPassClickerState;
  if (!state?.dispatchClick) {
    return JSON.stringify({
      ok: false,
      eventObserved: false,
      reason: 'Click state is unavailable',
      url: location.href,
      hasQueueId: !!localStorage.getItem('pp_uid')
    });
  }
  if (state.fallbackClickObserved) {
    return JSON.stringify({
      ok: true,
      eventObserved: true,
      alreadyObserved: true,
      fallback: true,
      url: location.href,
      hasQueueId: !!localStorage.getItem('pp_uid')
    });
  }
  if (state.serverTimeInFlight > 0 || state.enterInFlight > 0 ||
      state.enterRequests > 0 || state.enterSucceeded) {
    return JSON.stringify({
      ok: false,
      eventObserved: false,
      skipped: true,
      reason: 'Official queue handler activity is already present',
      serverTimeInFlight: state.serverTimeInFlight,
      enterInFlight: state.enterInFlight,
      enterRequests: state.enterRequests,
      enterSucceeded: state.enterSucceeded,
      url: location.href,
      hasQueueId: !!localStorage.getItem('pp_uid')
    });
  }
  return JSON.stringify(state.dispatchClick(true));
})()
'''


def log(message: str) -> None:
    now = datetime.now(EASTERN).isoformat(timespec="milliseconds")
    print(f"[{now}] {message}", flush=True)


def safari_javascript(source: str, timeout: float = 10.0) -> str:
    completed = subprocess.run(
        ["osascript", "-e", SAFARI_SCRIPT, source],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return completed.stdout.strip()


def read_server_clock(timeout: float = 2.0) -> tuple[dict, float, float]:
    request = urllib.request.Request(
        SERVER_TIME_URL,
        headers={"Cache-Control": "no-cache", "User-Agent": "pastapass-clicker/1.0"},
    )
    started_ms = time.time_ns() / 1_000_000
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.load(response)
    finished_ms = time.time_ns() / 1_000_000
    midpoint_ms = (started_ms + finished_ms) / 2
    offset_ms = float(payload["now"]) - midpoint_ms
    return payload, offset_ms, finished_ms - started_ms


def best_clock_sample(samples: int = 3) -> tuple[dict, float, float]:
    readings = []
    max_attempts = samples * 3
    deadline = time.monotonic() + CLOCK_SAMPLE_DEADLINE_SECONDS
    for attempt in range(1, max_attempts + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            readings.append(read_server_clock(timeout=min(2.0, remaining)))
        except Exception as exc:
            log(f"Server-clock sample {attempt} failed: {exc}")
        if len(readings) >= samples:
            break
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.05, remaining))

    if not readings:
        raise RuntimeError("Could not read the Pasta Pass server clock")
    if len(readings) < samples:
        log(f"Using {len(readings)} successful server-clock sample(s) instead of {samples}")
    return min(readings, key=lambda reading: reading[2])


def parse_browser_result(raw_result: str) -> dict:
    try:
        result = json.loads(raw_result)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Safari returned invalid JSON: {raw_result!r}") from exc
    if not isinstance(result, dict):
        raise RuntimeError(f"Safari returned an unexpected result: {result!r}")
    return result


def is_queue_transition(status: dict) -> bool:
    if status.get("hasQueueId"):
        return True
    url = str(status.get("url", ""))
    if not url:
        return False
    page_url = url.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    return page_url not in {"https://pastapass.com", "https://www.pastapass.com"}


def deliver_primary_click() -> dict:
    deadline = time.monotonic() + CLICK_DELIVERY_TIMEOUT_SECONDS
    attempt = 0
    last_failure = "unknown failure"

    while True:
        attempt += 1
        try:
            result = parse_browser_result(safari_javascript(CLICK_JS, timeout=2.0))
            if is_queue_transition(result):
                log(f"Queue transition appeared during click delivery: {result}")
                return result
            if result.get("ok") and result.get("eventObserved"):
                log(f"Click event confirmed on delivery attempt {attempt}: {result}")
                return result
            last_failure = str(result.get("reason") or "browser did not observe a click event")
        except Exception as exc:
            last_failure = str(exc)

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError(
                f"Buy Now click was not delivered after {attempt} attempt(s): {last_failure}"
            )
        log(f"Click delivery attempt {attempt} failed ({last_failure}); retrying")
        time.sleep(min(CLICK_RETRY_INTERVAL_SECONDS, remaining))


def wait_for_queue_transition() -> bool:
    started = time.monotonic()
    deadline = started + QUEUE_TRANSITION_TIMEOUT_SECONDS
    fallback_finished = False
    fallback_wait_logged = False
    last_status: dict = {}
    last_probe_error: str | None = None

    while time.monotonic() < deadline:
        time.sleep(0.25)
        try:
            last_status = parse_browser_result(safari_javascript(PROBE_JS, timeout=2.0))
            last_probe_error = None
        except Exception as exc:
            last_probe_error = str(exc)
            continue

        if is_queue_transition(last_status):
            log(f"Queue transition confirmed: {last_status}")
            return True

        if not fallback_finished and time.monotonic() - started >= FALLBACK_CLICK_AFTER_SECONDS:
            enter_activity = (
                last_status.get("enterInFlight", 0) > 0
                or last_status.get("enterRequests", 0) > 0
                or last_status.get("enterSucceeded", False)
            )
            if enter_activity:
                # A repeat click could create or replace a queue entry. Once the
                # official handler shows activity, only wait for its transition.
                fallback_finished = True
                log("Official queue-handler activity detected; duplicate fallback click suppressed")
                continue
            if last_status.get("serverTimeInFlight", 0) > 0:
                # The click handler is still checking whether the sale is live.
                # Let that request finish before deciding whether a retry is safe.
                if not fallback_wait_logged:
                    log("Official server-time check is still in flight; delaying fallback click")
                    fallback_wait_logged = True
                continue

            try:
                fallback = parse_browser_result(
                    safari_javascript(FALLBACK_CLICK_JS, timeout=2.0)
                )
                if is_queue_transition(fallback):
                    log(f"Queue transition appeared during fallback: {fallback}")
                    return True
                if fallback.get("ok") and fallback.get("eventObserved"):
                    fallback_finished = True
                    log(f"One guarded fallback click event was confirmed: {fallback}")
                elif fallback.get("skipped"):
                    # Re-probe if a request was merely in flight. A completed
                    # entry attempt permanently suppresses duplicate clicks.
                    if fallback.get("enterRequests", 0) > 0 or fallback.get("enterSucceeded"):
                        fallback_finished = True
                else:
                    log(f"Fallback click was not delivered: {fallback}")
            except Exception as exc:
                log(f"Fallback click check failed: {exc}")

    detail = f"last status: {last_status}" if last_status else f"last probe error: {last_probe_error}"
    log(f"Click was confirmed, but queue transition was not confirmed ({detail})")
    return False


def sleep_until(epoch_ms: float) -> None:
    while True:
        remaining = (epoch_ms - time.time_ns() / 1_000_000) / 1000
        if remaining <= 0:
            return
        if remaining > 60:
            time.sleep(min(30, remaining - 30))
        elif remaining > 2:
            time.sleep(min(1, remaining - 1))
        elif remaining > 0.050:
            time.sleep(remaining - 0.025)
        else:
            time.sleep(min(0.005, remaining))


def main() -> int:
    probe = safari_javascript(PROBE_JS)
    log(f"Safari target verified: {probe}")

    payload, offset_ms, rtt_ms = best_clock_sample()
    launch_ms = float(payload["launch"])
    launch_et = datetime.fromtimestamp(launch_ms / 1000, EASTERN)
    log(
        f"Launch is {launch_et.isoformat(timespec='seconds')}; "
        f"server clock offset {offset_ms:+.1f} ms (RTT {rtt_ms:.1f} ms)"
    )

    if payload.get("is_live"):
        log("Sale is already live; clicking immediately")
        local_target_ms = time.time_ns() / 1_000_000
    else:
        # Re-sync close to launch, when clock accuracy matters most.
        preliminary_target_ms = launch_ms - offset_ms
        resync_ms = preliminary_target_ms - 15_000
        if resync_ms > time.time_ns() / 1_000_000:
            log("Armed; waiting to perform final server-clock sync")
            sleep_until(resync_ms)

        payload, offset_ms, rtt_ms = best_clock_sample(samples=5)
        launch_ms = float(payload["launch"])
        local_target_ms = launch_ms - offset_ms
        log(f"Final sync complete: offset {offset_ms:+.1f} ms (best RTT {rtt_ms:.1f} ms)")

        # Measure the local AppleScript path so the command is issued early
        # enough for its JavaScript execution to land on the launch boundary.
        durations = []
        for attempt in range(1, 7):
            started = time.perf_counter()
            try:
                safari_javascript("location.href", timeout=2.0)
            except Exception as exc:
                log(f"Safari dispatch calibration {attempt} failed: {exc}")
                continue
            durations.append((time.perf_counter() - started) * 1000)
            if len(durations) == 3:
                break
        median_dispatch_ms = statistics.median(durations) if durations else 0.0
        lead_ms = min(20.0, median_dispatch_ms * 0.35) if durations else 0.0
        log(
            f"Safari dispatch median {median_dispatch_ms:.1f} ms; "
            f"issuing click with {lead_ms:.1f} ms dispatch lead"
        )
        local_target_ms -= lead_ms

    sleep_until(local_target_ms)
    deliver_primary_click()
    return 0 if wait_for_queue_transition() else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        log(f"ERROR: {exc}")
        raise
