/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

"use strict";

/* global ExtensionCommon, ExtensionUtils, ChromeUtils */

/* Thin bridge: the logic lives in modules/NulavioProfiles.sys.mjs so it can
   be tested directly. Errors cross to the page as their stable code only. */

/* onChanged is a persistent event (#1376). The Shell's background is an event page, which the engine suspends when
   idle: a plain EventManager's listener goes with it, and a change made meanwhile (a rename, a profile created or
   deleted) never reached the toolbar's tooltip or the link menu. Named by module and event, the engine keeps the
   listener primed while the page is suspended, and a change then wakes the page and is delivered to it. */
this.nulavioProfiles = class extends ExtensionCommon.ExtensionAPIPersistent {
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
    // The built-in add-on's files are also served from resource://, the only
    // scheme (with chrome:) the engine accepts for privileged modules.
    return ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioProfiles.sys.mjs").NulavioProfiles;
  }

  /* From the Shell's start, the engine's own profile menus go through Nulavio's lock check (U-T23). */
  onStartup() {
    try {
      this.module().guardLaunches();
    } catch (e) {
      console.error("Nulavio profiles", e);
    }
  }

  onShutdown(isAppShutdown) {
    if (!isAppShutdown) {
      this.module().unguardLaunches();
    }
  }

  getAPI(context) {
    const profiles = this.module();
    const call = fn => async (...args) => {
      try {
        return await fn(...args);
      } catch (e) {
        if (e?.code) {
          throw new ExtensionUtils.ExtensionError(e.code);
        }
        console.error(e);
        throw new ExtensionUtils.ExtensionError("unexpected");
      }
    };
    return {
      nulavioProfiles: {
        list: call(() => profiles.list()),
        options: call(() => profiles.options()),
        create: call(details => profiles.create(details)),
        switchTo: call((id, path) => profiles.switchTo(id, path ?? null)),
        here: call(() => profiles.here()),
        openTemporary: call(() => profiles.openTemporary()),
        markTemporary: call(text => profiles.markTemporary(text)),
        onChanged: new ExtensionCommon.EventManager({
          context,
          module: "nulavioProfiles", // the manifest's experiment_apis key
          event: "onChanged",
          extensionApi: this,
        }).api(),
      },
    };
  }
};
