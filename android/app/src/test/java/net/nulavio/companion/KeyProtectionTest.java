package net.nulavio.companion;

import android.security.keystore.KeyProperties;
import java.security.GeneralSecurityException;
import net.nulavio.companion.KeyBox.Protection;
import org.junit.Test;

import static net.nulavio.companion.KeyBox.protectionReportedBy;
import static org.junit.Assert.assertEquals;

public class KeyProtectionTest {
    @Test public void android11ReportsOnlyWhetherTheKeyIsInHardware() {
        assertEquals(Protection.HARDWARE, protectionReportedBy(() -> KeyBox.legacyLevel(true)));
        assertEquals(Protection.SOFTWARE, protectionReportedBy(() -> KeyBox.legacyLevel(false)));
    }

    @Test public void android12AndUpReportTheSpecificLevelWhenAvailable() {
        assertEquals(Protection.STRONGBOX, protectionReportedBy(() -> KeyProperties.SECURITY_LEVEL_STRONGBOX));
        assertEquals(Protection.TEE, protectionReportedBy(() -> KeyProperties.SECURITY_LEVEL_TRUSTED_ENVIRONMENT));
        assertEquals(Protection.HARDWARE, protectionReportedBy(() -> KeyProperties.SECURITY_LEVEL_UNKNOWN_SECURE));
        assertEquals(Protection.SOFTWARE, protectionReportedBy(() -> KeyProperties.SECURITY_LEVEL_SOFTWARE));
        assertEquals(Protection.UNKNOWN, protectionReportedBy(() -> KeyProperties.SECURITY_LEVEL_UNKNOWN));
        assertEquals(Protection.UNKNOWN, protectionReportedBy(() -> 12345));
    }

    @Test public void aFailedQueryShowsAnUndeterminedLevel() {
        assertEquals(Protection.UNKNOWN, protectionReportedBy(() -> { throw new GeneralSecurityException(); }));
        assertEquals(Protection.UNKNOWN, protectionReportedBy(() -> { throw new IllegalStateException(); }));
    }
}
