/* The one place that closes a Shell page's own tab (#700, #720, #741). The background runs it for every page
   (lib/tabs.js asks it to), so closes are decided one at a time per window.

   When the tab is its window's last visible one, removing it would close the window, and maybe the browser:
   a new tab is opened in that window first, then the page's tab is removed. Only visible tabs count, as in the
   engine's own last-tab check. Each page used to count and remove from its own document: two Shell pages that
   were a window's only tabs, closing at once (a timer on one, a click on the other), each counted the other,
   neither opened a new tab, and the second removal closed the window. Here a close in a window waits for the
   one before it there, so it counts after that removal took effect.

   What is left open (#774): the engine has no check-and-remove in one step, so a removal follows a look that is
   at least one round trip old when it lands. A tab navigated or dragged after the last look, or while its
   removal is on its way, is still removed: a navigated tab with the page it now shows, and a tab dragged to a
   window where it is the only visible one with that window. Each look reads the tab and the count in one call,
   so the time from that read to the removal is as short as the engine allows. Closing that gap would take the
   page removing its own tab once the background has decided (#774 says how); not done.

   No imports and no `browser` global: `tabs` is the extension's `browser.tabs`, or a fake in the unit tests. */

const MOVED = Symbol("moved");
const LEFT = "the page that asked left its tab";
const OPENS = 3; // new tabs one close may open, each looked at once it is open, when the person closes them

/** Returns `close(tabId, url)`: closes that tab, leaving its window open on a new tab when it is the last visible
    one, as long as the tab still shows `url` (the page that asked). Resolves when the tab was removed; rejects
    with the engine's error, or when the tab no longer shows that page, and the tab then stays. */
export function tabCloser(tabs) {
  const last = new Map(); // window id -> the last close queued in that window

  // Where the tab is now, refused when it no longer shows the page that asked: a tab navigated to another page
  // while its close waited holds that page now, and is never removed for the one that left.
  async function where(tabId, url) {
    const tab = await tabs.get(tabId);
    if (tab.url !== url) {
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
    if (tab.url !== url) {
      throw new Error(LEFT);
    }
    return all.some(other => other.id !== tabId && !other.hidden);
  }

  // A removal follows only a look that found another visible tab and came after an earlier look: a tab moved,
  // navigated or left alone while it was counted is decided again, and nothing is opened or removed for a tab
  // that left the page. A look always follows a new tab this close opened, so the person closing it is seen;
  // after OPENS of them the close is refused, and every one the person closed is gone, so none is left over.
  async function closeIn(windowId, tabId, url) {
    let opened = null; // the last new tab this close opened
    try {
      for (let look = 0, opens = 0; ; look++) {
        const others = await lookIn(windowId, tabId, url);
        if (others === MOVED) {
          return MOVED; // dragged to another window: counted there, after the closes queued there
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
        await takeBack(opened.id, windowId);
      }
    }
  }

  // The tab stays and its removal was never sent (it left the page, moved, or the close gave up): the new tab
  // opened for it goes again, so the window is as it was, but only when this read finds another visible tab
  // there, so it is not what closes the window (the same one-round-trip gap as above). It opened a look or two
  // before, too soon to be the person's. Anything that fails here leaves it open, as before #774.
  async function takeBack(newTab, windowId) {
    try {
      const visible = (await tabs.query({ windowId })).filter(tab => !tab.hidden);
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
  return async function close(tabId, url) {
    const windowId = await where(tabId, url);
    const before = last.get(windowId) ?? Promise.resolve();
    const mine = before.catch(() => {}).then(() => closeIn(windowId, tabId, url));
    last.set(windowId, mine);
    const done = () => {
      if (last.get(windowId) === mine) {
        last.delete(windowId);
      }
    };
    mine.then(done, done);
    return (await mine) === MOVED ? close(tabId, url) : true;
  };
}
