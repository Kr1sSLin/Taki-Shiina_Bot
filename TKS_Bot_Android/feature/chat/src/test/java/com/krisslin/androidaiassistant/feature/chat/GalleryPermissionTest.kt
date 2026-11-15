package com.krisslin.androidaiassistant.feature.chat

import android.Manifest
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class GalleryPermissionTest {
    @Test
    fun galleryAccessUsesThePermissionAvailableOnEachAndroidVersion() {
        assertTrue(galleryAccessGranted(32) { it == Manifest.permission.READ_EXTERNAL_STORAGE })
        assertTrue(galleryAccessGranted(33) { it == Manifest.permission.READ_MEDIA_IMAGES })
        assertTrue(galleryAccessGranted(34) { it == Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED })
        assertFalse(galleryAccessGranted(33) { it == Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED })
        assertFalse(galleryAccessGranted(34) { false })
    }
}
