#!/usr/bin/env python3
"""Framework caller owners and their patch implementations (v2.0.6.4)."""
FRAMEWORK_HOOKS = {
    'android/app/ActivityThread.smali': 'patch_activity_thread',
    'android/app/Instrumentation.smali': 'patch_instrumentation',
    'android/app/ApplicationPackageManager.smali': 'patch_app_pkg_manager',
    'android/provider/Settings$NameValueCache.smali': 'patch_name_value_cache',
    'android/security/keystore2/AndroidKeyStoreKeyPairGeneratorSpi.smali': 'patch_keystore_generator',
    'android/security/keystore2/AndroidKeyStoreSpi.smali': 'patch_keystore_spi',
    'android/security/KeyStoreSecurityLevel.smali': 'patch_keystore_security_level',
    'android/security/KeyStore2.smali': 'patch_keystore2',
}

OPTIONAL_FRAMEWORK_HOOKS = {
    'android/content/ContentProvider$Transport.smali': 'patch_content_provider_transport',
}
