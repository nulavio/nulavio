package net.nulavio.nv1;

import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;

/** Protocol nv1 helpers, byte for byte as the desktop's launcher/nulavio_launcher/vault/phone.py. */
public final class Nv1 {
    public static final byte[] CONTEXT = "nulavio/nv1/".getBytes(StandardCharsets.US_ASCII);
    public static final long CLOCK_SKEW = 120;
    /** A request may not claim to stay valid longer than one request lifetime (60 s) plus clock skew. */
    public static final long MAX_REQUEST_AHEAD = 60 + CLOCK_SKEW;
    /** A pairing invite may not claim to stay valid longer than one invite lifetime (300 s) plus clock skew (#797). */
    public static final long PAIRING_TTL = 300;
    public static final long MAX_PAIRING_AHEAD = PAIRING_TTL + CLOCK_SKEW;
    /**
     * Pairing version 2: the QR commits to a nonce the desktop reveals in its accept, and the 6 digits cover it
     * (ADR 0005, amendment of 2026-11-24). The phone refuses a QR of any other version, and the desktop a hello of
     * any other version: neither falls back.
     */
    public static final long PAIRING_VERSION = 2;
    public static final int NONCE_BYTES = 32;
    /**
     * The last line of a pairing ("paired") and of an unlock ("ok"), version 1 (#649): sealed under a key of that
     * session, over the outcome. A bare line (desktops before this version) or one of another version is refused as
     * unsupported-version, with no fallback; one that does not open as bad-status.
     */
    public static final long STATUS_VERSION = 1;

    private Nv1() {}

    /** Convert Unix epoch seconds to milliseconds without long overflow (#797). */
    public static long deadlineMillis(long epochSeconds) {
        if (epochSeconds > Long.MAX_VALUE / 1000L) {
            return Long.MAX_VALUE;
        }
        if (epochSeconds < Long.MIN_VALUE / 1000L) {
            return Long.MIN_VALUE;
        }
        return epochSeconds * 1000L;
    }

    /** Remaining positive socket timeout in milliseconds, clamped to [1, Integer.MAX_VALUE] without overflow (#797). */
    public static int remainingMillis(long deadlineMillis, long nowMillis) {
        if (deadlineMillis <= nowMillis) {
            return 1;
        }
        if (nowMillis <= Long.MAX_VALUE - Integer.MAX_VALUE && deadlineMillis >= nowMillis + Integer.MAX_VALUE) {
            return Integer.MAX_VALUE;
        }
        return (int) (deadlineMillis - nowMillis);
    }

    static byte[] bytesOf(Object part) {
        if (part instanceof byte[]) {
            return (byte[]) part;
        }
        if (part instanceof String) {
            return ((String) part).getBytes(StandardCharsets.UTF_8);
        }
        throw new IllegalArgumentException("part must be bytes or a string");
    }

    private static void lengthPrefixed(ByteArrayOutputStream out, Object... parts) {
        for (Object part : parts) {
            byte[] data = bytesOf(part);
            int n = data.length;
            out.write(n >>> 24);
            out.write(n >>> 16);
            out.write(n >>> 8);
            out.write(n);
            out.write(data, 0, n);
        }
    }

    /** BLAKE2b keyed with {@code key} over CONTEXT ‖ label ‖ 0x00 ‖ length-prefixed parts. */
    public static byte[] kdf(byte[] key, String label, Object... parts) {
        ByteArrayOutputStream message = new ByteArrayOutputStream();
        message.write(CONTEXT, 0, CONTEXT.length);
        byte[] l = label.getBytes(StandardCharsets.US_ASCII);
        message.write(l, 0, l.length);
        message.write(0);
        lengthPrefixed(message, parts);
        return Crypto.blake2b(key, message.toByteArray());
    }

    /** BLAKE2b-256 over length-prefixed parts. */
    public static byte[] transcript(Object... parts) {
        ByteArrayOutputStream message = new ByteArrayOutputStream();
        lengthPrefixed(message, parts);
        return Crypto.hash32(message.toByteArray());
    }

    public static Map<String, Object> seal(byte[] key, byte[] plaintext, byte[] ad) {
        byte[] nonce = Crypto.random(Crypto.NONCE_BYTES);
        Map<String, Object> box = new LinkedHashMap<>();
        box.put("n", B64.encode(nonce));
        box.put("c", B64.encode(Crypto.aeadEncrypt(key, nonce, plaintext, ad)));
        return box;
    }

    public static byte[] unseal(byte[] key, Object box, byte[] ad) {
        if (!(box instanceof Map)) {
            throw new PhoneRejected("bad-message");
        }
        Map<?, ?> m = (Map<?, ?>) box;
        if (!(m.get("n") instanceof String) || !(m.get("c") instanceof String)) {
            throw new PhoneRejected("bad-message");
        }
        return Crypto.aeadDecrypt(key, B64.decode((String) m.get("n")), B64.decode((String) m.get("c")), ad);
    }

    public static Map<String, Object> sealJson(byte[] key, Map<String, Object> obj, byte[] ad) {
        return seal(key, Json.canonical(obj), ad);
    }

    public static Map<String, Object> unsealJson(byte[] key, Object box, byte[] ad) {
        byte[] plain = unseal(key, box, ad);
        try {
            return Json.parseObject(plain);
        } finally {
            Crypto.wipe(plain);
        }
    }

    public static String idFor(byte[] signingKey) {
        byte[] h = Crypto.hash32(signingKey);
        byte[] first = new byte[16];
        System.arraycopy(h, 0, first, 0, 16);
        return B64.encode(first);
    }

    /** What the QR carries in place of the desktop's pairing nonce, which the accept reveals. */
    public static byte[] pairingCommitment(String invite, byte[] nonce) {
        return transcript("nv1/pair/commit", invite, nonce);
    }

    /** T of pairing version 2: both signatures and the keys k2/k3 cover it, the commitment included. */
    public static byte[] pairingTranscript(String invite, byte[] dePk, byte[] pePk, byte[] dsigPk, byte[] psigPk,
                                           byte[] pkxPk, String name, byte[] commitment) {
        return transcript("nv1/pair/v2", invite, dePk, pePk, dsigPk, psigPk, pkxPk, name, commitment);
    }

    /** The 6 digits, over the transcript and the desktop's nonce (checked against its commitment first). */
    public static String sasDigits(byte[] shared, byte[] t, byte[] nonce) {
        byte[] raw = kdf(shared, "pair/sas", t, nonce);
        long n = ((raw[0] & 0xffL) << 24) | ((raw[1] & 0xffL) << 16) | ((raw[2] & 0xffL) << 8) | (raw[3] & 0xffL);
        Crypto.wipe(raw);
        return String.format(Locale.ROOT, "%06d", n % 1_000_000L); // ASCII digits in every locale
    }

    /**
     * The key a phone envelope opens with, bound to the desktop that made it: the phone passes the signing
     * key of the desktop whose request it verified, so another paired desktop gets a key that opens
     * nothing (audit V3).
     */
    public static byte[] phoneKek(byte[] z, String profileId, String envelopeId, String phoneId, byte[] ephPk, byte[] dsigPk) {
        return kdf(z, "envelope/phone/desktop-bound", profileId, envelopeId, phoneId, ephPk, dsigPk);
    }

    public static byte[] responseKey(byte[] shared, byte[] requestHash) {
        return kdf(shared, "unlock/response", requestHash);
    }

    /** The key of a pairing's last line: from the QR secret, the exchange and the transcript, like k2 and k3. */
    public static byte[] pairingStatusKey(byte[] secret, byte[] shared, byte[] t) {
        return kdf(secret, "pair/status", shared, t);
    }

    /** The key of an unlock's last line: the response's exchange under a label of its own. */
    public static byte[] unlockStatusKey(byte[] shared, byte[] requestHash) {
        return kdf(shared, "unlock/status", requestHash);
    }

    static Map<String, Object> statusBody(String kind) {
        Map<String, Object> body = new java.util.TreeMap<>();
        body.put("t", kind);
        body.put("v", STATUS_VERSION);
        return body;
    }

    /**
     * Check a last line (as launcher/nulavio_launcher/vault/phone.py open_status): an error line throws its code, a
     * bare line or another version unsupported-version, anything else that is not this session's sealed {@code kind}
     * bad-status.
     */
    public static void openStatus(byte[] key, Map<String, Object> message, String kind, byte[] ad) {
        Object t = message.get("t");
        if ("error".equals(t)) {
            Object code = message.get("code");
            throw new PhoneRejected(code instanceof String && !((String) code).isEmpty() ? (String) code : "bad-message");
        }
        if (kind.equals(t) && !Long.valueOf(STATUS_VERSION).equals(message.get("v"))) {
            throw new PhoneRejected("unsupported-version"); // no fallback to the bare line
        }
        if (!kind.equals(t) || !(message.get("box") instanceof Map)) {
            throw new PhoneRejected("bad-status");
        }
        Map<String, Object> body;
        try {
            body = unsealJson(key, message.get("box"), ad);
        } catch (PhoneRejected e) {
            throw new PhoneRejected("bad-status");
        }
        if (!statusBody(kind).equals(body)) {
            throw new PhoneRejected("bad-status");
        }
    }

    public static byte[] concat(byte[]... parts) {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        for (byte[] p : parts) {
            out.write(p, 0, p.length);
        }
        return out.toByteArray();
    }

    public static byte[] ascii(String s) {
        return s.getBytes(StandardCharsets.US_ASCII);
    }

    public static byte[] requestSigningInput(Map<String, Object> request) {
        return concat(ascii("nv1/unlock/request"), Json.canonical(request));
    }

    public static byte[] responseSigningInput(byte[] requestHash, Map<String, Object> payload) {
        return concat(ascii("nv1/unlock/response"), requestHash, Json.canonical(payload));
    }
}
