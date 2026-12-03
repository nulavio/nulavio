# nulavio.net landing: the «Adiante» direction

Status: 2026-11-30, phase 2 of [#173](https://github.com/nulavio/nulavio/issues/173), in [pull request #890](https://github.com/nulavio/nulavio/pull/890). This record replaces the choice in [site-visual-direction.md](site-visual-direction.md) («Rota»): the maintainer saw that landing built and rejected its look on 2026-11-28 as "too generic, too long, too technical (even the commit id)", asked for "a more modern, stylized look" inspired by other sites and never copied from them, and approved this direction on mock-ups on 2026-11-28 and 2026-11-30 ("pode decidir com o recomendado": every open item takes the recommendation given with it). The rules that hold whatever the look are still [site-redesign.md](site-redesign.md)'s, except where this record says a decision changed them.

## The idea

*On still night water, the only lit thing is your browser, moving forward.* The name is the symbol's line, «Navegue adiante».

- **Two dark stages and a calm middle.** The hero and the closing stage are dark for every visitor ("dark is the brand's home", guidelines §9); the middle follows the visitor's theme.
- **Water, not sky.** The only light is the brand's own current (`ambience-to` over `ambience-from`), low in the frame, as in the link previews. Nothing is lit above the one hairline the window rests on: no sky, dawn, stars or seascape.
- **One lit object: the real window**, large, resting on that line, cut by the right edge and by the stage's floor. Never a rebuilt window.
- **Five cards, one idea each**: a number, a heading, at most one sentence, one visual (the "plate"), and the fine line that says what it costs. Each card's edge is the security grammar of its feature and only of its feature: the amber edge and the word for Guard, the double frame for agents.
- **Mint is the visitor's route**: the slogan's second line, the route tick, the forward wake, the primary button, focus. It never means "safe".
- **Short**: 4 771 px at 1440 and 7 480 px at 390 in Portuguese when the mock-up was measured (the old landing: about 10 000 and 15 600).

## Decisions (the maintainer's)

| | Decision | Where it shows |
|---|---|---|
| D1 | The landing carries no technical data. The recorded scenes, the full comparison, the count of changed defaults, the versions and where a capture comes from are on the engineering pages | `#captures` and `#comparison` there; `test_site.py` reads the landing's text, alt text and labels for a commit, build, hash, loopback address or version |
| D2 | The hero and the closing stage are always dark | `data-theme="dark"` on them |
| D3 | Inter is served from the site's own origin | `site/inter.css`, `site/assets/fonts/` (the file of Fedora's signed `rsms-inter-vf-fonts` 4.1, with `OFL.txt`), `font-src 'self'`, [LICENSES.md](../../LICENSES.md), guidelines §5 |
| D4 | Display type past the type table | guidelines §5 |
| D5 | The comparison keeps four rows; the fingerprinting row is in the full table on the engineering page. On a phone each criterion is Nulavio's answer and the four others two by two | `#compare`; `#comparison` on the engineering pages |
| D6 | One waitlist form, in the closing stage; the hero links to it | `#join` |
| D7 | One line in the footer says what the pictures are and links to how they were made | the footer |
| D8 | Card 01's heading is «Já vem protegido.» / "Comes protected." It is never used alone (no link preview, no social card): the approved sentence that qualifies it stays right under it | card 01 |
| D9 | No strip of links under the hero. The Portuguese page spells it «alfa» | the eyebrow, the title, the description, the closing stage |
| D10 | The hairline under the slogan stays | `.hero-water::before` |
| D11 | What left the cards: 03's two sentences that its unlock list repeats, 04's sentence about the engine's defences, 05's line about the assistant. 02's routing sentence stays, as the caption | 05's line is the first line of the engineering pages' 8.1, verbatim; the rest below, "Text that left the landing" |
| D14, D15 | The drawn visuals (the lanes, the unlock rails, the reach chart) stay; the Guard review is cut under its last plain line, the same cut as the approved mock-up, so the picture file (`guard-top-narrow-*`) ends on the first finding's title («Autoridade certificadora adicionada» / "Certificate authority added"), and the plate's floor hides that title (the picture's last 12.8 %): the page shows the review down to its last plain line, and the alt text says no more | cards 02 to 05 |
| | The hero window was captured again on a reserved `.example` name, with the band in view and a fuller sample page | `scripts/site/capture_site.py`, `site/assets/shots/manifest.json` |

## The captures

Every picture on the landing is one unaltered rectangle of a real window's screenshot, shown at its true size or smaller.

- **The hero** (`window-*`, and `window-corner-*` below 520 px) is the run of 2026-11-30: the engine build of the other captures (`20261119020726`, Firefox 160.0.1) with the Shell of `9022b24`. The window loads `https://banco.example/extrato` (`bank.example/statement` in English), names RFC 2606 reserves: only in the throwaway capture profile do they reach the script's page server, through a proxy script for that one host and a test certificate authority made for the run. HTTPS-Only stays on; the capture refuses a window whose connection is not shown as verified. The script change was not committed when the capture ran, so the manifest says "changed tree" for these pictures, and the engineering page repeats it.
- **The bands and the Guard review** are the run of 2026-11-27. `guard-top-narrow-*` is the landing's cut of the narrow review, made by `capture_site.py` (`CUTS`).
- The page's sample statement has a scrollbar colour of its own: without it the headless engine drew a light scrollbar track in the dark theme in two runs. Why is not established (the headless engine, or a product defect), and the dark window is on the engineering page only.

## New copy, approved

The maintainer approved these lines with the rest of the verdict on 2026-11-30 ("pode decidir com o recomendado"). Everything else on the landing is approved wording or a line already published on `main`, verbatim. These lines are new, or a published line cut or moved; none says more than the claims sheet (#176) allows.

| Where | pt-BR | en |
|---|---|---|
| Title | «Nulavio: navegador para Linux com privacidade · Alfa» (was «· Alpha»: D9 says alfa everywhere) | unchanged |
| Description | «… Conheça o Nulavio e a versão alfa para Fedora e Ubuntu.» | "… Discover Nulavio and the alpha release for Fedora and Ubuntu." |
| Header | the navigation's name «Seções» | "Sections" |
| Hero | the eyebrow «Alfa para Fedora e Ubuntu» (was «Alpha …») | unchanged |
| Hero picture | «Uma janela do Nulavio no perfil Bancos, protegido, com as abas na lateral: Extrato do mês, aberto, Contas a pagar e Reserva.» | "A Nulavio window in the Banking profile, protected, with tabs down the side: Monthly statement, open, Bills to pay and Savings." |
| Cards | the labels «Proteção», «Perfis», «Perfis protegidos», «Guard», «IA» | "Protection", "Profiles", "Protected profiles", "Guard", "AI" |
| 01 | «Já vem protegido.» (D8); the approved list sentence and the published one as one paragraph | "Comes protected." |
| 02 | the routing sentences of the claims sheet, split into heading, clause and caption; the sample profiles «Trabalho», «Bancos», «Pessoal» with «logins», «cookies», «histórico», «extensões» under each; «Perfis de exemplo»; «Perfil temporário: apagado quando você fecha a última janela dele.»; «Faixa de um perfil Temporário, com a borda tracejada.» | the same in English |
| 03 | the heading and the two sentences of #928; «Faixa do perfil Bancos, marcado como Protegido.» | the same in English |
| 04 (corrected after the approval, OpenCodeReview round 4 of 2026-11-30, open to the maintainer's veto: the approved line said every change can be undone, and for `user.js` or a native-messaging manifest Guard only shows the file; the second sentence is now the claims sheet's C13, verbatim. The alt text is unchanged: the plate's floor hides the first finding's title, so it describes what the page shows) | «Na abertura seguinte, o Guard mostra as mudanças que ele acompanha, como extensões, certificados e configurações de proteção. Você mantém cada uma, ou desfaz quando o Guard consegue.»; «A revisão do Guard no perfil Pessoal: «Mudanças feitas fora do Nulavio».» (the approved line ended «…, e você decide se desfaz ou mantém.») | "On the next launch, Guard shows the changes it watches, such as extensions, certificates and protective settings. You keep each one, or undo it where Guard can."; "Guard's review in the Personal profile: “Changes made outside Nulavio”." |
| 05 (corrected after the approval, #1147, 2026-11-30, open to the maintainer's veto: the approved sentence gave the agent's own profile with no «por padrão», and the fine line said that in Full control the agent «faz o que você faria»; an agent given one of the user's profiles works there, and the browser's internal pages are offered to no agent. Both now follow the claims sheet's C15) | «Conecte o Claude Code, o Codex ou outro cliente MCP. Por padrão, cada agente trabalha num perfil próprio, longe dos seus logins, no nível de autonomia que você escolher; ele só entra num perfil seu se você liberar.»; «Parada de emergência: um clique e nenhum agente age mais pelo navegador.»; «Níveis de autonomia»; the fine line «em Controle total, o agente faz tudo sem perguntar, inclusive scripts, cookies e os perfis que você der a ele, e por isso esse nível pede uma confirmação à parte. As páginas internas do navegador continuam fechadas para qualquer agente.» | the same in English: "By default each agent works in a profile of its own, away from your logins, at the autonomy level you choose; it enters one of your profiles only if you allow it."; "in Full control, the agent does everything without asking, including scripts, cookies and the profiles you give it, which is why this level asks for a separate confirmation. The browser's internal pages stay closed to every agent." |
| Comparison | «A tabela completa está no documento de engenharia →» | "The full table is in the engineering document →" |
| Comparison, «Perfis cifrados no disco» (corrected after the approval; the coordinator's decision of 2026-11-30 under the maintainer's standing word, open to his veto) | Mullvad Browser «**Não:** apaga histórico e cookies ao fechar; guarda favoritos e arquivos baixados», Tor Browser «**Não:** apaga histórico e cookies ao fechar; guarda favoritos e downloads»; on the engineering pages «…; favoritos e arquivos baixados ficam no disco» and «…; favoritos, downloads e senhas salvas ficam no disco». The published «Não guarda: apaga tudo ao fechar» was wrong by both projects' own documentation. Sources: the [Tor Project's privacy policy](https://www.torproject.org/about/privacy_policy/) («Bookmarks and downloads created by users are saved to the local device and are not deleted automatically»; saved passwords are in the local configuration data) and Mullvad's [hard facts](https://mullvad.net/en/browser/hard-facts) page («What will be saved … Bookmarks you create»; the page says only that downloads are not added to the download library, not that the downloaded files are removed, so they stay on disk) | "**No:** clears history and cookies on close; keeps bookmarks and downloaded files" and "…; keeps bookmarks and downloads"; on the engineering pages "…; bookmarks and downloaded files stay on disk" and "…; bookmarks, downloads and saved passwords stay on disk" |
| Questions | «Quanto custa?»: «Gratuito e de código aberto, sob a MPL-2.0. Sem anúncios e sem conta.» | "Free and open source, under the MPL-2.0. No ads and no account." |
| Closing stage | the published line without its last sentence; «Alfa: mantenha outro navegador instalado.»; «Ícone do aplicativo Nulavio» | "Alpha: keep another browser installed."; "The Nulavio app icon" |
| Footer | «As imagens são capturas de janelas reais do Nulavio, abrindo páginas de teste. Como foram feitas →» | "The pictures are captures of real Nulavio windows, showing test pages. How they were made →" |
| Engineering page | sections 12 and 13: the published comparison and scenes, moved; the paragraphs of 13 and Figure 1's caption are new; 05's assistant line, moved verbatim, opens 8.1; a scene's cut is «{n} s cortados» (was «{n} s de espera cortados»: the seconds hold the script's preparation and a fixed pause too, #894) | the same in English ("{n} s cut", was "{n} s of waiting cut") |

## Corrected after publication (2026-12-03)

The coordinator's decisions of 2026-12-03, under the maintainer's standing word of 2026-11-30 ("pode decidir com o recomendado"), open to his veto. OpenCodeReview found these on #890 (round 4, review 6120000820). Copy only: the markup, the diagrams' shapes and the look are unchanged.

| Where | pt-BR | en |
|---|---|---|
| Lead, both landings ([#1122](https://github.com/nulavio/nulavio/issues/1122)): only a protected profile is encrypted (C09) | «…; cifra no disco os perfis que você protege.» (was «cifra seus perfis no disco») | "…; it encrypts the profiles you protect on disk." (was "it encrypts your profiles on disk") |
| Comparison, «Perfis cifrados no disco», Nulavio's cell on the landing (#1122). The phone stays «em breve» here: the claims sheet's C11 keeps it "coming soon" in the material until [#227](https://github.com/nulavio/nulavio/issues/227) closes | «**Sim,** os perfis que você protege: com senha ou login do sistema; celular e chave FIDO2 em breve» | "**Yes,** the profiles you protect: with a password or the system login; phone and FIDO2 key coming soon" |
| Card 03's fine line (#1122): C09's sentence on the system login, verbatim, before the published one. The card's at-rest sentence is unchanged. Round 1 of OpenCodeReview on #1182: C09 and this line also say that an empty keyring password leaves the copy open with no password (threat model U-T1) | «se você escolher o login do sistema como forma de abrir, um programa rodando com o seu usuário consegue pegar a chave no seu chaveiro destrancado mesmo com o perfil bloqueado, e uma cópia do disco levada junto com o chaveiro abre com a sua senha de login, ou sem senha nenhuma se a senha do chaveiro for vazia. Não existe chave mestra do Nulavio. …» | "if you choose the system login as a way to open it, a program running as you can take the key from your unlocked keyring even while the profile is locked, and a copy of the disk taken together with the keyring opens with your login password, or with no password at all if the keyring's password is empty. There is no Nulavio master key. …" |
| Engineering pages, «Escolha o Nulavio se» (#1122) | «… com trabalho e vida pessoal separados, e cifrados no disco os perfis que você protege, …» (was «separados e cifrados») | "… with work and personal life kept apart, and the profiles you protect encrypted on disk, …" (was "kept apart and encrypted") |
| Engineering pages, the fingerprinting row, Mullvad Browser and Tor Browser ([#1123](https://github.com/nulavio/nulavio/issues/1123)) | «A mais forte: feito para que os usuários se pareçam» (was «todos parecem iguais») | "The strongest: designed so that its users look alike" (was "everyone looks alike") |
| Engineering pages, «Escolha outro se» (#1123) | «quer sumir na multidão, num navegador feito para que os usuários se pareçam: **Mullvad Browser**.» (was «igual a todos os outros usuários») | "you want to vanish in the crowd, in a browser designed so that its users look alike: **Mullvad Browser**." (was "identical to every other user") |
| Engineering pages, the status entry «Desbloqueio pelo celular» ([#1124](https://github.com/nulavio/nulavio/issues/1124)): every release since 160.0-0.5 carries the signed APK (the release assets; `packaging/release.json` names `companion_apk`). The engineering pages are not built from that field, so they date the claim instead of pointing at the download page, which leaves the Companion out without it (round 1 of OpenCodeReview on #1182) | «… e toda versão alpha desde a 160.0-0.5 (14/11/2026) traz o app assinado (o APK do Nulavio Companion) nas versões do projeto; a verificação num celular de verdade com esse APK assinado ainda falta (issue #227). O F-Droid só lista …» | "… and every alpha release since 160.0-0.5 (2026-11-14) carries the signed app (the Nulavio Companion APK) on the project's releases; the check on a real phone with that signed APK is still to do (issue #227). F-Droid lists …" |
| Engineering pages, Figure 4's descriptions (`d2w-d`, `d2t-d`) and its drawn labels (#1124) | «Ainda não prontas: o celular, cujo app assinado vem nas versões alpha desde a 160.0-0.5, ainda sem a verificação num celular de verdade com esse app (issue #227), e a chave de segurança FIDO2, planejada, que ainda não existe.»; the labels «Ainda não prontas», «app assinado na versão;» «teste no celular: #227» | "Not ready yet: the phone, whose signed app the alpha releases carry since 160.0-0.5, not yet checked on a real phone with that app (issue #227), and the FIDO2 security key, planned, which does not exist yet."; the labels "Not ready yet", "signed app in the release;" "real-phone check: #227" (the tall figure: "signed app ships; check: #227") |
| Engineering pages, the full comparison's Nulavio cell (#1122, #1124) | «Sim, os perfis que você protege: com senha ou login do sistema; pelo celular, com o app assinado que vem nas versões alpha desde a 160.0-0.5, ainda sem a verificação num celular de verdade com esse app (issue #227); chave FIDO2 planejada» | "Yes, the profiles you protect: with a password or the system login; by phone, with the signed app the alpha releases carry since 160.0-0.5, not yet checked on a real phone with that app (issue #227); FIDO2 key planned" |

Sources for #1123, read on 2026-12-03 as pages (no script or archive fetched):

- The Tor Project's home page, [torproject.org](https://www.torproject.org/), under fingerprinting: "Tor Browser aims to make all users look the same, …".
- Mullvad's [browser page](https://mullvad.net/en/browser): "We use different techniques to give similar fingerprints to all users." and "Mullvad Browser has been developed with the purpose and ambition for all its users to appear as one"; its philosophy, "hide in the crowd".
- Both say what they aim at, not that it holds for every reading. PrivacyTests.org's results the engineering pages link to (`tests/fixtures/privacytests/published.json`, issue of 2026-11-09, read 2026-11-20) agree: of its 24 fingerprinting rows, Mullvad Browser and Tor Browser pass 21 each, the most of any browser there (LibreWolf 20), and fail three, among them the AudioContext fingerprint, which gives two different values across the five runs of each. So the row keeps «A mais forte» / "The strongest" and drops the promise that all users look the same.

## Text that left the landing

On the engineering pages now: the full comparison (with the fingerprinting row, verbatim), «Escolha o Nulavio se» / «Escolha outro se», the three recorded scenes with their transcripts and what was edited, the count of changed defaults, and 05's line, «O assistente usa o serviço de IA que você preferir, até um modelo rodando no seu computador.» / "The assistant uses the AI service you prefer, even a model running on your own computer.", which opens 8.1 (D11).

Not placed anywhere yet, kept here verbatim for the engineering page:

- 04: «Recusa abrir um perfil com as defesas do motor desligadas.» / "Refuses to open a profile whose engine defences were switched off."
- 03: «Para abrir, use a senha do perfil ou o login do sistema. Em breve, também a biometria do celular, com o Nulavio Companion, e uma chave de segurança FIDO2.» / "To open it, use the profile's password or your system login. Coming soon: your phone's biometrics, with Nulavio Companion, and a FIDO2 security key." (the unlock list on the card says the same four things)
- «Também vem de fábrica» / "Also built in" (passwords, search suggestions, DNS, downloads, Linux, open source) and the questions about availability, the engine, extensions, other systems and the waitlist's data: as published on `main` before this change (`git show 1c34163a:site/index.html`); the waitlist page still says what the list keeps.

Settled under the maintainer's word of 2026-11-30, and what is left:

- Two rows of the old comparison stay off every table until they have new wording: «Sistemas» (it said "Fedora primeiro, depois Ubuntu", and Ubuntu is out) and «Cada site no perfil certo, sozinho» ("sozinho" says more than the routing rules do); [#1092](https://github.com/nulavio/nulavio/issues/1092).
- The question about other systems ended with a sentence saying the phone unlocks profiles today; wherever it returns, it stops at «decidimos a ordem.» / "decide the order." until that is settled (#227).
- The footer keeps the published engine and trademarks line; the claims sheet has another wording for it.
- The Portuguese title keeps «· Alfa» (D9: alfa everywhere).
- The dark capture's light scrollbar (above) is left as it is; [#1092](https://github.com/nulavio/nulavio/issues/1092).
- Two recorded scenes on the engineering pages still show a loopback address in their pixels, and the routed link's transcript names it; recording them again on `.example` names is [#1092](https://github.com/nulavio/nulavio/issues/1092).
- The link-preview pictures (`og-*.png`) still show the old hero (#199).
- A reader's own larger root font (24 px and up) crowds the cards' drawn visuals; browser zoom does not ([#1091](https://github.com/nulavio/nulavio/issues/1091)).
- The rest of what is left (captures no page uses, the font's weight, the text below to place) is [#1092](https://github.com/nulavio/nulavio/issues/1092).

## How it was checked

`tests/unit/test_site.py` holds what a test can read: the page's ids and their order, five cards with one fine line each, the unlock list's two coming methods, the comparison's shape and month, one form, no script, no style attribute, no colour literal, none of the band's or the chrome's tokens in `landing.css`, every animation under `prefers-reduced-motion: no-preference`, the first view (the font included) under 1.5 MB, each picture's size from the manifest, each cut a rectangle of its picture, the Portuguese spelling, and no technical data on the landing. Whether a sentence is one of the claims sheet's is a person's check; the table above is what that check has to read.

Pictures of the built page: [assets/site-landing/](assets/site-landing/).
