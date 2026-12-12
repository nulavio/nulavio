# Web services on a click: translation

Status: implemented 2026-11-16 (#156). The module is
[`NulavioServices.sys.mjs`](../../browser/shell/modules/NulavioServices.sys.mjs); the maintainer's decision is on #156
(the preset list). Page summaries with a web service (#154) were built and moved to After 1.0 by the feature review of
2026-11-17 (#453): the assistant already summarises a page. They are kept on the branch
`agent/claude/feat-page-summaries-after-1-0`.

## What the person gets

- **Translation stays on the device by default.** The engine's own translation is unchanged: it runs on the
  computer, after downloading its models once per pair of languages ([connections](../security/new-profile-connections.md#on-use-translation-and-web-services)).
- **Web translation services** are listed in Settings › Idiomas, after the engine's own group, by name in alphabetical
  order, none added: DeepL, Google Translate, Kagi Translate, a LibreTranslate instance the person types (Nulavio never
  picks a public one, the rule of SearXNG), or the address of any other service. Once added, the page menu offers
  "Traduzir seleção com …" and, for a service that translates pages, "Traduzir página com …". The target language follows
  the browser's, and Settings can change it.
- Services' own extensions (DeepL's, Kagi's) are not bundled. Settings says they can be installed from addons.mozilla.org.

## What leaves the browser, and when

Nothing until the click on an item that names the service. Then:

| Service | Receives | How |
|---|---|---|
| A translation service, on a selection | The selected text (cut at 5,000 characters) and the target language | In the address of a new tab. DeepL and LibreTranslate put the text in the fragment (after `#`), which the browser does not send in the request; their page reads it there |
| A translation service, on a page | The address of the page the menu was opened on, without its fragment (the part after `#`, which never goes to the page's own server and may hold a key or a token), and the target language; nothing if the tab has moved to another page since (#1176) | In the address of a new tab; the service then fetches the page itself |

A service that fetches an address is never offered one it should not fetch: not an address on this computer
(`localhost`, loopback), a private, shared, link-local, site-local, multicast, documentation, benchmarking or
reserved address (IPv4 and IPv6), an IPv6 address that carries an IPv4 one (mapped, compatible, NAT64, 6to4, Teredo), a
name ending in a local suffix (`.local`, `.localdomain`, `.internal`, `.lan`, `.home`, `.box`, `.router`, `.home.arpa`
and a few more) or in `.onion`, a host without a dot (an intranet name), an address with a user name, or anything that is not an
`http(s)` page. The menu item stays, unusable, and says why. Private windows show none of these items unless the person
ticks "Oferecer estes serviços também nas janelas privadas"; then the service opens in a private tab.

When the page menu has more than one of the Shell's items (two translation services, or one and "Perguntar ao assistente" on a selection), the engine puts them in a submenu named after the Shell, "Nulavio Shell"; with one, it stays at the top level (#483).

The Shell's background page, which draws these items, is an event page: the engine suspends it when idle and keeps its
menu items meanwhile, on disk and across restarts, and Settings changes the list without waking it. So an item's id
stands for its service and use: it is the SHA-256 of the module's item id as JSON text, so it carries no address (a LibreTranslate
instance's path) into the engine's record on disk, and a custom name is kept as saved. A click finds the item of the
person's list now with that id and opens it only while the service is still there: an item of a service removed since
sends nothing, and never goes to the service now in its place. Each drawing first removes every
web-services item the engine holds, an earlier page's included, read from the engine's own record of the add-on's
items (`ExtensionMenus`, an engine module that the menus API uses; `test_web_services` test_08 checks it on the build) (#1145).
The first menu shown after a drawing that removed or made an item is drawn again, since it may show the items from before it (the menu that woke the
page shows an earlier page's), if it calls for a web-services item or shows one: a link's menu is left as it is. A menu's items are checked in the drawings' queue, so a drawing never removes
them halfway through. A drawing with no service at all leaves an open menu, the assistant's item in it, as it is.

Names are judged by their form, not resolved: a local host with a name that looks public is not recognised (S23).

What is left, written as residual risk R80: a page's address can still carry a secret in its query (a token a site
put there), and a web service then receives it on the click; the person chose that service and that click.

## The addresses, and where they come from

All of them are in `SERVICES` in the module, in one place. A service the person adds is a template validated like a
search template: `https://` only, a host that is not built from the page, no user name or password, and only the
placeholders that kind of service takes (`{text}` or `{url}`, and `{lang}`).

| Service | Selection | Page | Read on 2026-11-16 from |
|---|---|---|---|
| DeepL | `https://www.deepl.com/translator#xx/{lang}/{text}` | — | Kagi's public bang list ([kagisearch/bangs](https://github.com/kagisearch/bangs) at `af28e0bd`, `!deepl`); `xx` is DeepL's "detect" |
| Google Translate | `https://translate.google.com/?sl=auto&tl={lang}&text={text}&op=translate` | `https://translate.google.com/translate?sl=auto&tl={lang}&u={url}` | Google's own address form |
| Kagi Translate | `https://translate.kagi.com/?from=auto&to={lang}&text={text}` | `https://translate.kagi.com/<address without scheme>?to={lang}` | [Kagi's URL parameters page](https://help.kagi.com/kagi/translate/url-parameters.html) and the `!kt` bang |
| LibreTranslate | `<instance>?source=auto&target={lang}#q={text}` | — | Its web page's code, `libretranslate/templates/app.js.template` on `main` |

Not verified: that each service shows the text or the page as expected once opened. The tests check the address each
item opens and that nothing is sent before the click; they cancel every request to the services. Kagi Translate needs
an account and were not opened signed in. How Kagi Translate reads a page address that has its own `?` (Nulavio
encodes it so the query stays in the path; the fragment is removed before) or characters such as `&` and `%2F` (sent as
the page's address has them) is not documented by Kagi.
