/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

"use strict";

/* global ExtensionCommon, ExtensionUtils, ChromeUtils */

/* onChanged is a persistent event (#1378), as nulavioProfiles' is (#1376). The Shell's background is an event page,
   which the engine suspends when idle: a plain EventManager's listener goes with it, and a light/dark change made
   meanwhile left the toolbar's profile icon in the other scheme's ink until something else woke the page. Named by
   module and event, the engine keeps the listener primed while the page is suspended, and a change then wakes the page
   and is delivered to it. Subscribing calls nothing by itself (NulavioPersonalise.subscribe), so priming the listener
   after each suspension does not wake the page again. */
this.nulavioPersonalise = class extends ExtensionCommon.ExtensionAPIPersistent {
  // Experiment scripts share one scope: no top-level declarations here.
  PERSISTENT_EVENTS = {
    // Called with the live page's `fire`, or with a primed one while it is suspended (`convert` swaps in the woken
    // page's). A primed `fire.async` queues the change and starts the page.
    onChanged({ fire }) {
      const unregister = this.module().subscribe(() => fire.async());
      return {
        unregister,
        convert(woken) {
          fire = woken;
        },
      };
    },
  };

  module() {
    return ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioPersonalise.sys.mjs").NulavioPersonalise;
  }

  getAPI(context) {
    const NulavioPersonalise = this.module();
    const call = fn => async (...args) => {
      try {
        return await fn(...args);
      } catch (e) {
        if (e?.code) throw new ExtensionUtils.ExtensionError(e.code);
        console.error(e);
        throw new ExtensionUtils.ExtensionError("personalise-failed");
      }
    };
    return {
      nulavioPersonalise: {
        state: call(() => NulavioPersonalise.state()),
        // One settings page (ADR 0008). The caller names where; the host knows which pane that is.
        openSettings: call((where, replace) =>
          ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioSettings.sys.mjs").NulavioSettings.openFor(
            context.xulBrowser?.browsingContext?.topChromeWindow,
            where ?? "",
            replace ? context.xulBrowser : null
          )
        ),
        onChanged: new ExtensionCommon.EventManager({
          context,
          module: "nulavioPersonalise", // the manifest's experiment_apis key
          event: "onChanged",
          extensionApi: this,
        }).api(),
      },
    };
  }
};
