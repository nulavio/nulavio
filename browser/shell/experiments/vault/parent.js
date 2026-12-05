/* This Source Code Form is subject to the terms of the Mozilla Public
 * License, v. 2.0. If a copy of the MPL was not distributed with this
 * file, You can obtain one at http://mozilla.org/MPL/2.0/. */

"use strict";

/* global ExtensionAPI, ExtensionUtils, ChromeUtils */

/* Thin bridge: the logic lives in modules/NulavioVault.sys.mjs so it can be
   tested directly. Errors cross to the page as their stable code only. */

this.nulavioVault = class extends ExtensionAPI {
  module() {
    return ChromeUtils.importESModule("resource://builtin-addons/nulavio-shell/modules/NulavioVault.sys.mjs").NulavioVault;
  }

  getAPI() {
    const vault = this.module();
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
      nulavioVault: {
        capabilities: call(() => vault.capabilities()),
        status: call((id, path) => vault.status(id, path ?? null)),
        unlock: call((id, method, secret, url, path) => vault.unlock(id, method, secret ?? null, url ?? null, path ?? null)),
        lockCurrent: call(() => vault.lockCurrent()),
        createProtected: call(details => vault.createProtected(details)),
        change: call((id, op, details) => vault.change(id, op, details)),
        rekeyCheck: call(id => vault.rekeyCheck(id)),
        rekey: call((id, details) => vault.rekey(id, details)),
        openUnlockPage: call((id, url, path) => vault.openUnlockPage(id, url ?? null, "selector", path ?? null)),
        phoneStart: call((id, kind, details) =>
          vault.phoneStart(id, kind, { current: details?.current ?? null, path: details?.path ?? null })
        ),
        phoneSession: call((session, action, match) => vault.phoneSession(session, action, match ?? false)),
        phoneOpen: call((id, url, path) => vault.phoneOpen(id, url ?? null, path ?? null)),
      },
    };
  }
};
