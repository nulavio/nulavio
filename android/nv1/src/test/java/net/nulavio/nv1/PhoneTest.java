package net.nulavio.nv1;

import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertFalse;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import java.util.Map;
import java.util.TreeMap;
import org.junit.Test;

/** What the phone keeps and refuses without a desktop (the protocol itself: test_companion_protocol.py). */
public class PhoneTest {
    @Test
    public void publicStateHoldsNoSecret() {
        Secrets secrets = Secrets.generate();
        Phone phone = Phone.create("Pixel", secrets, () -> 0L);
        String state = new String(Json.canonical(phone.toState()), java.nio.charset.StandardCharsets.US_ASCII);
        Map<String, Object> keys = secrets.toJson();
        assertFalse(state.contains((String) keys.get("sig_sk")));
        assertFalse(state.contains((String) keys.get("kx_sk")));
        assertFalse(phone.toState().containsKey("sig_sk") || phone.toState().containsKey("kx_sk"));
        Phone again = Phone.fromState(phone.toState(), () -> 0L);
        assertEquals(phone.phoneId(), again.phoneId());
        assertTrue(again.owns(Secrets.fromBytes(secrets.toBytes())));
        assertFalse(again.owns(Secrets.generate()));
    }

    @Test
    public void namesAreLimitedLikeTheDesktopDoes() {
        String longName = "x".repeat(70) + "😀";
        Phone phone = Phone.create(longName, Secrets.generate(), () -> 0L);
        assertEquals(64, phone.name().codePointCount(0, phone.name().length()));
    }

    @Test
    public void foreignSecretsAndUnknownDesktopsAreRefused() {
        Phone phone = Phone.create("Pixel", Secrets.generate(), () -> 0L);
        Map<String, Object> request = Json.parseObject("{\"r\":{\"desktop_id\":\"nobody\"},\"sig\":\"AA\"}");
        try {
            phone.check(request);
            fail();
        } catch (PhoneRejected e) {
            assertEquals("unpaired-desktop", e.code);
        }
        try {
            phone.answer(request, Phone.Answer.APPROVE, Secrets.generate());
            fail();
        } catch (PhoneRejected e) {
            assertEquals("bad-state", e.code);
        }
        assertEquals("unlock", Phone.kindOf(request));
        assertEquals("pair", Phone.kindOf(Json.parseObject("{\"v\":2,\"i\":\"a\",\"s\":\"b\"}")));
        assertEquals("pair", Phone.kindOf(Json.parseObject("{\"v\":1,\"i\":\"a\",\"s\":\"b\"}"))); // refused by scan
        assertEquals(null, Phone.kindOf(Json.parseObject("{\"v\":2}")));
    }

    @Test
    public void unlockRequestsWithoutAStringDesktopIdAreRefused() {
        // #676: a missing or non-String desktop_id reached the TreeMap lookup and crashed the scan.
        Secrets secrets = Secrets.generate();
        Map<String, Object> state = Phone.create("Pixel", secrets, () -> 0L).toState();
        Map<String, Object> paired = new TreeMap<>();
        paired.put("dsig_pk", B64.encode(Crypto.ed25519Keypair()[1]));
        paired.put("name", "Desktop");
        Map<String, Object> desktops = new TreeMap<>();
        desktops.put("some-desktop", paired);
        state.put("desktops", desktops);
        Phone phone = Phone.fromState(state, () -> 0L);
        for (String text : new String[] {"{\"r\":{},\"sig\":\"x\"}", "{\"r\":{\"desktop_id\":1},\"sig\":\"x\"}",
                "{\"r\":{\"desktop_id\":null},\"sig\":\"x\"}", "{\"r\":{\"desktop_id\":[\"a\"]},\"sig\":\"x\"}"}) {
            Map<String, Object> request = Json.parseObject(text);
            assertEquals("unlock", Phone.kindOf(request));
            try {
                phone.check(request);
                fail("check accepted: " + text);
            } catch (PhoneRejected e) {
                assertEquals("bad-message", e.code);
            }
            try {
                phone.answer(request, Phone.Answer.DECLINE, secrets);
                fail("answer accepted: " + text);
            } catch (PhoneRejected e) {
                assertEquals("bad-message", e.code);
            }
        }
    }

    @Test
    public void anInviteWithASecretOfTheWrongSizeIsRefused() {
        Desktop desktop = new Desktop();
        Phone phone = Phone.create("Pixel", Secrets.generate(), () -> desktop.now);
        for (int size : new int[] {0, 31, 33, 65}) {
            Map<String, Object> qr = desktop.qr(2);
            qr.put("s", B64.encode(new byte[size]));
            try {
                phone.scan(qr);
                fail("a secret of " + size + " bytes must be refused");
            } catch (PhoneRejected e) {
                assertEquals("bad-message", e.code);
            }
        }
    }

    @Test
    public void anInviteWithoutAUsableSigningKeyOrExpiryIsNotANulavioCode() {
        // #769 review: a bad "d" was read only once the computer answered, and a missing "e" said "expired".
        Desktop desktop = new Desktop();
        Phone phone = Phone.create("Pixel", Secrets.generate(), () -> desktop.now);
        Object[][] cases = {{"d", null}, {"d", 7L}, {"d", "not base64!"}, {"d", B64.encode(new byte[31])},
            {"d", B64.encode(new byte[33])}, {"e", null}, {"e", "1300"}};
        for (Object[] change : cases) {
            Map<String, Object> qr = desktop.qr(2);
            if (change[1] == null) {
                qr.remove((String) change[0]);
            } else {
                qr.put((String) change[0], change[1]);
            }
            try {
                phone.scan(qr);
                fail("accepted " + change[0] + "=" + change[1]);
            } catch (PhoneRejected e) {
                assertEquals(change[0] + "=" + change[1], "bad-message", e.code);
            }
        }
    }

    @Test
    public void aSignedRequestWithoutANumericExpiryIsMalformedNotExpired() {
        byte[][] dsig = Crypto.ed25519Keypair();
        Secrets secrets = Secrets.generate();
        Map<String, Object> state = Phone.create("Pixel", secrets, () -> 0L).toState();
        Map<String, Object> paired = new TreeMap<>();
        paired.put("dsig_pk", B64.encode(dsig[1]));
        paired.put("name", "Desktop");
        Map<String, Object> desktops = new TreeMap<>();
        desktops.put("some-desktop", paired);
        state.put("desktops", desktops);
        Phone phone = Phone.fromState(state, () -> 0L);
        for (Object expiry : new Object[] {null, "300"}) {
            Map<String, Object> r = new TreeMap<>();
            r.put("desktop_id", "some-desktop");
            if (expiry != null) {
                r.put("expiry", expiry);
            }
            Map<String, Object> signed = new TreeMap<>();
            signed.put("r", r);
            signed.put("sig", B64.encode(Crypto.sign(dsig[0], Nv1.requestSigningInput(r))));
            try {
                phone.check(signed);
                fail("accepted expiry=" + expiry);
            } catch (PhoneRejected e) {
                assertEquals("expiry=" + expiry, "bad-message", e.code);
            }
        }
    }

    /** A desktop of pairing version 2, in Java, enough to answer one hello (the real one: test_companion_protocol.py). */
    private static final class Desktop {
        final long now = 1_000;
        final String invite = "invite-test";
        final byte[][] de = Crypto.x25519Keypair();
        final byte[][] dsig = Crypto.ed25519Keypair();
        final byte[] secret = Crypto.random(32);
        final byte[] nonce = Crypto.random(Nv1.NONCE_BYTES);
        final byte[] commitment = Nv1.pairingCommitment(invite, nonce);
        byte[] shared;
        byte[] t;

        Map<String, Object> qr(long version) {
            Map<String, Object> qr = new TreeMap<>();
            qr.put("v", version);
            qr.put("i", invite);
            qr.put("k", B64.encode(de[1]));
            qr.put("s", B64.encode(secret));
            qr.put("d", B64.encode(dsig[1]));
            qr.put("c", B64.encode(commitment));
            qr.put("a", "");
            qr.put("e", now + 300);
            return qr;
        }

        /** The accept, revealing {@code revealed} as the nonce. */
        Map<String, Object> accept(Map<String, Object> hello, Phone phone, byte[] psig, byte[] pkx, byte[] revealed) {
            byte[] pe = B64.decode((String) hello.get("pe"));
            shared = Crypto.x25519(de[0], pe);
            t = Nv1.pairingTranscript(invite, de[1], pe, dsig[1], psig, pkx, phone.name(), commitment);
            Map<String, Object> body = new TreeMap<>();
            body.put("dkx", B64.encode(Crypto.x25519Keypair()[1]));
            body.put("name", "Desktop");
            body.put("sig", B64.encode(Crypto.sign(dsig[0], Nv1.concat(Nv1.ascii("nv1/pair/desktop"), t))));
            body.put("n", B64.encode(revealed));
            Map<String, Object> accept = new TreeMap<>();
            accept.put("i", invite);
            accept.put("box", Nv1.sealJson(Nv1.kdf(secret, "pair/k2", shared, t), body, Nv1.ascii(invite)));
            return accept;
        }
    }

    /** A last line as the desktop seals it (launcher/nulavio_launcher/vault/phone.py seal_status). */
    static Map<String, Object> sealed(byte[] key, String kind, String ad) {
        Map<String, Object> message = Nv1.statusBody(kind);
        message.put("box", Nv1.sealJson(key, Nv1.statusBody(kind), Nv1.ascii(ad)));
        return message;
    }

    /** Ways to get a last line wrong, each with the code the phone gives: #649. */
    @SuppressWarnings("unchecked")
    static Object[][] wrongLines(Map<String, Object> real, String kind, Map<String, Object> foreign) {
        Map<String, Object> bare = new TreeMap<>();
        bare.put("t", kind);
        Map<String, Object> noVersion = new TreeMap<>(real);
        noVersion.remove("v");
        Map<String, Object> otherVersion = new TreeMap<>(real);
        otherVersion.put("v", 2L);
        Map<String, Object> noBox = new TreeMap<>(real);
        noBox.remove("box");
        Map<String, Object> altered = new TreeMap<>(real);
        Map<String, Object> box = new TreeMap<>((Map<String, Object>) real.get("box"));
        String c = (String) box.get("c");
        box.put("c", (c.charAt(0) == 'A' ? "B" : "A") + c.substring(1));
        altered.put("box", box);
        Map<String, Object> otherOutcome = new TreeMap<>(real);
        otherOutcome.put("t", "paired".equals(kind) ? "ok" : "paired");
        return new Object[][] {{"bare", bare, "unsupported-version"}, {"no version", noVersion, "unsupported-version"},
            {"another version", otherVersion, "unsupported-version"}, {"no box", noBox, "bad-status"},
            {"altered box", altered, "bad-status"}, {"another session's", foreign, "bad-status"},
            {"another outcome", otherOutcome, "bad-status"}};
    }

    /** A phone that confirmed a pairing with {@code desktop}; the confirmation itself is not checked here. */
    private static Phone confirmed(Desktop desktop) {
        Secrets secrets = Secrets.generate();
        Phone phone = Phone.create("Pixel", secrets, () -> desktop.now);
        Map<String, Object> hello = phone.scan(desktop.qr(2));
        phone.onAccept(desktop.accept(hello, phone, secrets.sigPk(), secrets.kxPk(), desktop.nonce));
        phone.confirm(secrets);
        return phone;
    }

    @Test
    public void theDesktopIsRecordedOnlyOnceItsSealedPairedOpens() {
        Desktop desktop = new Desktop();
        Phone phone = confirmed(desktop);
        assertTrue(phone.desktops().isEmpty()); // confirming is not being paired
        phone.onPaired(sealed(Nv1.pairingStatusKey(desktop.secret, desktop.shared, desktop.t), "paired", desktop.invite));
        assertEquals(1, phone.desktops().size());
        assertTrue(phone.toState().toString().contains(B64.encode(desktop.dsig[1])));
    }

    @Test
    @SuppressWarnings("unchecked")
    public void aBareOrAlteredPairedRecordsNothing() {
        Desktop other = new Desktop();
        confirmed(other);
        Map<String, Object> foreign = sealed(Nv1.pairingStatusKey(other.secret, other.shared, other.t), "paired",
                other.invite);
        for (int i = 0; i < wrongLines(foreign, "paired", foreign).length; i++) {
            Desktop desktop = new Desktop();
            Phone phone = confirmed(desktop);
            Map<String, Object> own = sealed(Nv1.pairingStatusKey(desktop.secret, desktop.shared, desktop.t), "paired",
                    desktop.invite);
            Object[] wrong = wrongLines(own, "paired", foreign)[i];
            try {
                phone.onPaired((Map<String, Object>) wrong[1]);
                fail(wrong[0] + " must be refused");
            } catch (PhoneRejected e) {
                assertEquals((String) wrong[0], wrong[2], e.code);
            }
            assertTrue((String) wrong[0], phone.desktops().isEmpty());
            assertEquals((String) wrong[0], "{}", phone.toState().get("desktops").toString());
        }
        Phone phone = confirmed(new Desktop());
        Map<String, Object> error = new TreeMap<>();
        error.put("t", "error");
        error.put("code", "sas-mismatch");
        try {
            phone.onPaired(error);
            fail();
        } catch (PhoneRejected e) {
            assertEquals("sas-mismatch", e.code);
        }
        assertTrue(phone.desktops().isEmpty());
    }

    private static int indexOf(Object name) {
        String[] names = {"bare", "no version", "another version", "no box", "altered box", "another session's",
            "another outcome"};
        return java.util.Arrays.asList(names).indexOf(name);
    }

    /** A desktop paired with {@code phone}'s keys, and one signed request to it. */
    private static final class Unlocking {
        final byte[][] dsig = Crypto.ed25519Keypair();
        final byte[][] session = Crypto.x25519Keypair();
        final Secrets secrets = Secrets.generate();
        final Phone phone;
        final Map<String, Object> request = new TreeMap<>();
        final Map<String, Object> r = new TreeMap<>();

        Unlocking() {
            Map<String, Object> state = Phone.create("Pixel", secrets, () -> 1_000L).toState();
            Map<String, Object> paired = new TreeMap<>();
            paired.put("dsig_pk", B64.encode(dsig[1]));
            paired.put("name", "Desktop");
            Map<String, Object> desktops = new TreeMap<>();
            desktops.put(Nv1.idFor(dsig[1]), paired);
            state.put("desktops", desktops);
            phone = Phone.fromState(state, () -> 1_000L);
            r.put("v", 1L);
            r.put("req_id", B64.encode(Crypto.random(16)));
            r.put("op", "unlock-profile");
            r.put("profile_id", "profile");
            r.put("profile_name", "Work");
            r.put("desktop_id", Nv1.idFor(dsig[1]));
            r.put("desktop_name", "Desktop");
            r.put("envelope_id", "envelope");
            r.put("phone_id", phone.phoneId());
            r.put("eph_pk", B64.encode(Crypto.x25519Keypair()[1]));
            r.put("s_pk", B64.encode(session[1]));
            r.put("expiry", 1_060L);
            request.put("r", r);
            request.put("sig", B64.encode(Crypto.sign(dsig[0], Nv1.requestSigningInput(r))));
        }

        Map<String, Object> answer() {
            return phone.answer(request, Phone.Answer.APPROVE, secrets);
        }

        /** The desktop's sealed "ok" for this request. */
        Map<String, Object> ok() {
            byte[] shared = Crypto.x25519(session[0], secrets.kxPk());
            return sealed(Nv1.unlockStatusKey(shared, Crypto.hash32(Json.canonical(r))), "ok", (String) r.get("req_id"));
        }
    }

    @Test
    public void onlyTheSealedOkSaysUnlocked() {
        Unlocking u = new Unlocking();
        u.answer();
        u.phone.onUnlocked(u.ok());
        try {
            u.phone.onUnlocked(u.ok()); // one line per answered request
            fail();
        } catch (PhoneRejected e) {
            assertEquals("bad-state", e.code);
        }
    }

    @Test
    @SuppressWarnings("unchecked")
    public void aBareOrAlteredOkIsNotASuccess() {
        Unlocking earlier = new Unlocking();
        Map<String, Object> foreign = earlier.ok();
        for (String name : new String[] {"bare", "no version", "another version", "no box", "altered box",
                "another session's", "another outcome", "the phone's own box"}) {
            Unlocking u = new Unlocking();
            Map<String, Object> response = u.answer();
            Map<String, Object> real = u.ok();
            Map<String, Object> line;
            String code;
            if (name.equals("the phone's own box")) {
                line = new TreeMap<>(real);
                line.put("box", response.get("box"));
                code = "bad-status";
            } else {
                Object[] wrong = wrongLines(real, "ok", foreign)[indexOf(name)];
                line = (Map<String, Object>) wrong[1];
                code = (String) wrong[2];
            }
            try {
                u.phone.onUnlocked(line);
                fail(name + " must be refused");
            } catch (PhoneRejected e) {
                assertEquals(name, code, e.code);
            }
            try {
                u.phone.onUnlocked(real); // the key is gone with the refused line
                fail(name);
            } catch (PhoneRejected e) {
                assertEquals(name, "bad-state", e.code);
            }
        }
        Unlocking declined = new Unlocking();
        declined.phone.answer(declined.request, Phone.Answer.DECLINE, declined.secrets);
        try {
            declined.phone.onUnlocked(declined.ok()); // no approval: nothing to confirm
            fail();
        } catch (PhoneRejected e) {
            assertEquals("bad-state", e.code);
        }
    }

    @Test
    public void theDigitsCoverTheNonceTheQrCommittedTo() {
        Desktop desktop = new Desktop();
        Secrets secrets = Secrets.generate();
        Phone phone = Phone.create("Pixel", secrets, () -> desktop.now);
        Map<String, Object> hello = phone.scan(desktop.qr(2));
        assertEquals(2L, hello.get("v"));
        String digits = phone.onAccept(desktop.accept(hello, phone, secrets.sigPk(), secrets.kxPk(), desktop.nonce));
        assertEquals(Nv1.sasDigits(desktop.shared, desktop.t, desktop.nonce), digits);
    }

    @Test
    public void aNonceTheQrDidNotCommitToIsRefused() {
        Desktop desktop = new Desktop();
        Secrets secrets = Secrets.generate();
        Phone phone = Phone.create("Pixel", secrets, () -> desktop.now);
        for (byte[] revealed : new byte[][] {Crypto.random(Nv1.NONCE_BYTES), new byte[0]}) {
            Map<String, Object> hello = phone.scan(desktop.qr(2));
            try {
                phone.onAccept(desktop.accept(hello, phone, secrets.sigPk(), secrets.kxPk(), revealed));
                fail("the digits must not be shown");
            } catch (PhoneRejected e) {
                assertEquals("bad-commitment", e.code);
            }
            assertEquals(null, phone.pairingDesktopName());
            assertTrue(phone.desktops().isEmpty());
        }
    }

    @Test
    public void anotherPairingVersionIsRefused() {
        Desktop desktop = new Desktop();
        Phone phone = Phone.create("Pixel", Secrets.generate(), () -> desktop.now);
        for (long version : new long[] {1, 3}) {
            try {
                phone.scan(desktop.qr(version));
                fail("version " + version + " must be refused");
            } catch (PhoneRejected e) {
                assertEquals("unsupported-version", e.code);
            }
        }
        Map<String, Object> withoutCommitment = desktop.qr(2);
        withoutCommitment.remove("c");
        try {
            phone.scan(withoutCommitment);
            fail("an invite without a commitment must be refused");
        } catch (PhoneRejected e) {
            assertEquals("bad-message", e.code);
        }
    }

    @Test
    public void aPairingExpiryFarInTheFutureIsRefusedAndDeadlinesNeverOverflow() {
        Desktop desktop = new Desktop();
        Phone phone = Phone.create("Pixel", Secrets.generate(), () -> desktop.now);
        // Exact upper bound (300 s invite TTL + 120 s clock skew) is still accepted.
        Map<String, Object> atBound = desktop.qr(2);
        atBound.put("e", desktop.now + Nv1.MAX_PAIRING_AHEAD);
        assertEquals(2L, phone.scan(atBound).get("v"));
        phone.cancelPairing();

        // Past the bound: 1 s past, a day ahead, Long.MAX_VALUE / 1000 + 1, an 18-digit value, and Long.MAX_VALUE.
        long[] tooFar = new long[] {
            desktop.now + Nv1.MAX_PAIRING_AHEAD + 1,
            desktop.now + 86_400L,
            Long.MAX_VALUE / 1000L + 1,
            999_999_999_999_999_999L,
            Long.MAX_VALUE,
        };
        for (long expiry : tooFar) {
            Map<String, Object> qr = desktop.qr(2);
            qr.put("e", expiry);
            try {
                phone.scan(qr);
                fail("expiry " + expiry + " must be refused");
            } catch (PhoneRejected e) {
                assertEquals("bad-message", e.code);
            }
        }

        // Deadline arithmetic preserves exact boundary seconds and clamps without overflow or negative truncation.
        long nowMs = desktop.now * 1000L;
        assertEquals(300_000, Nv1.remainingMillis(Nv1.deadlineMillis(desktop.now + 300), nowMs));
        assertEquals(1, Nv1.remainingMillis(nowMs, nowMs));
        assertEquals(1, Nv1.remainingMillis(nowMs - 5000L, nowMs));
        assertEquals((Long.MAX_VALUE / 1000L) * 1000L, Nv1.deadlineMillis(Long.MAX_VALUE / 1000L));
        assertEquals((Long.MIN_VALUE / 1000L) * 1000L, Nv1.deadlineMillis(Long.MIN_VALUE / 1000L));
        assertEquals(Long.MAX_VALUE, Nv1.deadlineMillis(Long.MAX_VALUE / 1000L + 1));
        assertEquals(Long.MIN_VALUE, Nv1.deadlineMillis(Long.MIN_VALUE / 1000L - 1));
        assertEquals(Long.MAX_VALUE, Nv1.deadlineMillis(999_999_999_999_999_999L));
        assertEquals(Integer.MAX_VALUE, Nv1.remainingMillis(Nv1.deadlineMillis(Long.MAX_VALUE / 1000L + 1), nowMs));
        assertEquals(Integer.MAX_VALUE, Nv1.remainingMillis(Nv1.deadlineMillis(999_999_999_999_999_999L), nowMs));
        assertEquals(Integer.MAX_VALUE, Nv1.remainingMillis(Nv1.deadlineMillis(desktop.now + 30L * 86_400L), nowMs));
        assertEquals(Integer.MAX_VALUE, Nv1.remainingMillis(Long.MAX_VALUE, -1L));
        assertEquals(Integer.MAX_VALUE, Nv1.remainingMillis(0L, Long.MIN_VALUE));
        assertEquals(Integer.MAX_VALUE - 1, Nv1.remainingMillis(Long.MAX_VALUE, Long.MAX_VALUE - Integer.MAX_VALUE + 1L));
    }
}
