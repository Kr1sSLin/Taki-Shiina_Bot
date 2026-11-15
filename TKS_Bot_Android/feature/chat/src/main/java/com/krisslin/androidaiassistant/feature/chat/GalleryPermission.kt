package com.krisslin.androidaiassistant.feature.chat

import android.Manifest

internal fun galleryPermissions(sdk: Int): Array<String> = when {
    sdk >= 34 -> arrayOf(Manifest.permission.READ_MEDIA_IMAGES, Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED)
    sdk >= 33 -> arrayOf(Manifest.permission.READ_MEDIA_IMAGES)
    else -> arrayOf(Manifest.permission.READ_EXTERNAL_STORAGE)
}

internal fun galleryAccessGranted(sdk: Int, isGranted: (String) -> Boolean): Boolean =
    galleryPermissions(sdk).any(isGranted)
