/* The one place that closes a Shell page's own tab (#700, #720, #741). The background runs it for every page
   (lib/tabs.js asks it to), so closes are decided one at a time per window.

   When the tab is its window's last visible one, removing it would close the window, and maybe the browser:
   a new tab is opened in that window first, then the page's tab is removed. Only visible tabs count, as in the
   engine's own last-tab check. Each page used to count and remove from its own document: two Shell pages that
   were a window's only tabs, closing at once (a timer on one, a click on the other), each counted the other,
   neither opened a new tab, and the second removal closed the window. Here a close in a window waits for the
   one before it there, so it counts after that removal took effect.

   The engine has no check-and-remove in one step, so a removal follows a look that is at least one round trip
   old when it lands (#774). Each look reads the tab and the count in one call, so the time from that read to
   the removal is as short as the engine allows. A navigation that has started in the tab, though its address
   has not changed yet, refuses the close (#1394): a look reads whether the tab is loading with its address, and
   while a close runs the closer also listens to the engine's tab events, from the moment it is asked. A load that
   started before that (a page that sets its address and asks to close in one script, #1433) was reported to the
   background before the close was asked, so only a look sees it. A page asks to close only once its own document
   has loaded (lib/tabs.js), so a load a look finds is never that page's own. A tab that is dragged, leaves the
   window or is hidden there while a close runs sends the close back to look again before anything is removed.
   A new tab it opened and then closes again (takeBack) is left open when the engine reports a tab leaving,
   closed or hidden in that window as it counts.

   What is left open: an event reaches the background one message after the engine sent it, and a removal
   reaches the engine one message after the background sent it. A navigation that starts, or a drag that
   lands, in that one round trip before the removal arrives is still not seen: a navigated tab is removed with
   the page it now shows, and a tab dragged to a window where it is the only visible one closes that window
   (takeBack's removal has the same gap). Closing it would take the page removing its own tab once the
   background has decided (option 1 of #1394), which brings back what #753 removed: a page that never answers
   leaves its tab. Not done.

   No imports and no `browser` global: `tabs` is the extension's `browser.tabs`, or a fake in the unit tests. */

const MOVED = Symbol("moved");
const LEFT = "the page that asked left its tab";
const OPENS = 3; // new tabs one close may open, each looked at once it is open, when the person closes them
const AGAIN = 3; // looks one close may take again because the window changed after one (#1394)

/** Returns `close(tabId, url)`: closes that tab, leaving its window open on a new tab when it is the last visible
    one, as long as the tab still shows `url` (the page that asked). Resolves when the tab was removed; rejects
    with the engine's error, or when the tab no longer shows that page or started loading another, and the tab
    then stays. */
export function tabCloser(tabs) {
  const last = new Map(); // window id -> the last close queued in that window

  // Whether the tab still shows the page that asked, and is not loading another one: a tab navigated to another
  // page holds that page now, or will once its load commits, and is never removed for the one that left.
  const stays = (tab, url) => tab.url === url && tab.status !== "loading";

  // Where the tab is now, refused when it no longer shows the page that asked or started to leave it.
  async function where(tabId, url) {
    const tab = await tabs.get(tabId);
    if (!stays(tab, url)) {
      throw new Error(LEFT);
    }
    return tab.windowId;
  }

  // One look: the tab that asked and its window's tabs, read in one call, so the page it shows, the window it is
  // in and the count are from the same moment (two calls answered apart let a tab dragged or navigated between
  // them be removed). Whether another visible tab is there, or MOVED when the tab is no longer in that window.
  async function lookIn(windowId, tabId, url) {
    const all = await tabs.query({ windowId });
    const tab = all.find(other => other.id === tabId);
    if (!tab) {
      await where(tabId, url); // left the page, or gone: refused; anywhere else: counted where it is now
      return MOVED;
    }
    if (!stays(tab, url)) {
      throw new Error(LEFT);
    }
    return all.some(other => other.id !== tabId && !other.hidden);
  }

  // What the engine reports while one close runs (#1394), from the moment it is asked, the wait behind the
  // closes before it in its window included. `left`: the tab started loading another document, or shows
  // another address, which a look sees too, unless the load started and ended between two looks.
  // `changed`: since the last look began, the tab was dragged or moved, or a tab left the window the close
  // counts in (`windowId`), was closed there or hidden, so that look's count may no longer hold. Listened to
  // only while the close runs.
  function watch(tabId, url) {
    const seen = { left: false, changed: false, windowId: null };
    const updated = (id, change, tab) => {
      if (id === tabId && (change.status === "loading" || (change.url !== undefined && change.url !== url))) {
        seen.left = true;
      } else if (change.hidden === true && tab?.windowId === seen.windowId) {
        seen.changed = true;
      }
    };
    const moved = id => {
      if (id === tabId) {
        seen.changed = true;
      }
    };
    const detached = (id, info) => {
      if (id === tabId || info?.oldWindowId === seen.windowId) {
        seen.changed = true;
      }
    };
    const removed = (id, info) => {
      if (info?.windowId === seen.windowId) {
        seen.changed = true;
      }
    };
    const listeners = [
      [tabs.onUpdated, updated],
      [tabs.onAttached, moved],
      [tabs.onMoved, moved],
      [tabs.onDetached, detached],
      [tabs.onRemoved, removed],
    ];
    for (const [event, listener] of listeners) {
      event.addListener(listener);
    }
    seen.stop = () => {
      for (const [event, listener] of listeners) {
        event.removeListener(listener);
      }
    };
    return seen;
  }

  // A removal follows only a look that found another visible tab and came after an earlier look, with nothing
  // reported since that look began: a tab moved, navigated or left alone while it was counted is decided again
  // (up to AGAIN times), and nothing is opened or removed for a tab that left the page or started to. A look
  // always follows a new tab this close opened, so the person closing it is seen; after OPENS of them the close
  // is refused, and every one the person closed is gone, so none is left over.
  async function closeIn(windowId, tabId, url, seen) {
    let opened = null; // the last new tab this close opened
    seen.windowId = windowId;
    try {
      for (let look = 0, opens = 0, again = 0; ; look++) {
        seen.changed = false;
        const others = await lookIn(windowId, tabId, url);
        if (others === MOVED) {
          return MOVED; // dragged to another window: counted there, after the closes queued there
        }
        if (seen.left) {
          throw new Error(LEFT); // loading another page: what it shows next is never removed for this one
        }
        if (others && look > 0 && seen.changed) {
          if (again === AGAIN) {
            throw new Error("the window kept changing while the tab closed");
          }
          again++;
          continue; // the window changed after the look began: look again
        }
        if (others && look > 0) {
          opened = null; // kept from here on: it keeps the window open, and a refused removal may come late
          await tabs.remove(tabId);
          return true;
        }
        if (!others) {
          if (opens === OPENS) {
            throw new Error("the window kept changing while the tab closed");
          }
          opens++;
          try {
            opened = await tabs.create({ windowId });
          } catch (e) {
            // Its window may have closed because the tab left it (dragged out alone): counted where it is now.
            if ((await where(tabId, url)) !== windowId) {
              return MOVED;
            }
            throw e;
          }
        }
      }
    } finally {
      if (opened) {
        await takeBack(opened.id, windowId, seen);
      }
    }
  }

  // The tab stays and its removal was never sent (it left the page, moved, or the close gave up): the new tab
  // opened for it goes again, so the window is as it was, but only when this read finds another visible tab
  // there, so it is not what closes the window, and only when the engine reported no tab leaving, closed or
  // hidden in that window while it read (#1394; the same one-round-trip gap as above). It opened a look or two
  // before, too soon to be the person's. Anything that fails here leaves it open, as before #774.
  async function takeBack(newTab, windowId, seen) {
    try {
      seen.windowId = windowId;
      seen.changed = false;
      const visible = (await tabs.query({ windowId })).filter(tab => !tab.hidden);
      if (seen.changed) {
        return; // left open: the count it read may no longer hold
      }
      if (visible.some(tab => tab.id === newTab) && visible.some(tab => tab.id !== newTab)) {
        await tabs.remove(newTab);
      }
    } catch {
      // left open
    }
  }

  // A close waits for the whole of the one before it in its window, however long that takes: a removal that asks
  // first (a page that warns before it is left) is still pending while the person answers, and a close counted
  // before that answer would count that tab as staying.
  async function closeWatched(tabId, url, seen) {
    const windowId = await where(tabId, url);
    const before = last.get(windowId) ?? Promise.resolve();
    const mine = before.catch(() => {}).then(() => closeIn(windowId, tabId, url, seen));
    last.set(windowId, mine);
    const done = () => {
      if (last.get(windowId) === mine) {
        last.delete(windowId);
      }
    };
    mine.then(done, done);
    return (await mine) === MOVED ? closeWatched(tabId, url, seen) : true;
  }

  return async function close(tabId, url) {
    const seen = watch(tabId, url);
    try {
      return await closeWatched(tabId, url, seen);
    } finally {
      seen.stop();
    }
  };
}
