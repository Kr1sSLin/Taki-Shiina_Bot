package com.krisslin.androidaiassistant.feature.chat

import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.DarkMode
import androidx.compose.material.icons.filled.LightMode
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.layout.boundsInRoot
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.krisslin.androidaiassistant.core.ui.R as UiR
import com.krisslin.androidaiassistant.core.ui.theme.LocalThemeRevealAnchor

@Composable
fun ChatTopBarRow(
    bgDark: Boolean,
    bgBitmap: ImageBitmap,
    bgScreenSize: IntSize,
    isDarkMode: Boolean,
    contactName: String,
    statusText: String,
    levelName: String,
    continuousDays: Int,
    balance: Int,
    onToggleTheme: () -> Unit,
    onNavigateToSettings: () -> Unit,
    onReconnect: () -> Unit,
    onNavigateToProfile: () -> Unit,
    modifier: Modifier = Modifier
) {
    Column(modifier.fillMaxWidth().padding(start = 20.dp, end = 20.dp, top = 20.dp), verticalArrangement = Arrangement.spacedBy(16.dp)) {
        BoxWithConstraints(Modifier.fillMaxWidth()) {
            val contactWidth = minOf(173.4.dp, maxWidth - 146.dp)
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
                ContactCard(bgDark, bgBitmap, bgScreenSize, contactName, statusText, Modifier.width(contactWidth))
                ActionsCard(bgDark, bgBitmap, bgScreenSize, isDarkMode, onToggleTheme, onNavigateToSettings, onReconnect)
            }
        }
        LevelEntryChip(levelName, continuousDays, balance, onNavigateToProfile, Modifier.fillMaxWidth())
    }
}

@Composable
private fun ContactCard(
    bgDark: Boolean,
    bgBitmap: ImageBitmap,
    bgScreenSize: IntSize,
    contactName: String,
    statusText: String,
    modifier: Modifier = Modifier
) {
    val shape = RoundedCornerShape(24.65.dp)
    LiquidGlassContainer(bgDark, bgBitmap, bgScreenSize, shape, modifier.height(49.3.dp)) {
        Box(Modifier.matchParentSize().border(1.dp, Color.White.copy(alpha = if (bgDark) 0.23f else 0.62f), shape))
        Row(Modifier.matchParentSize().padding(start = 5.95.dp, end = 8.dp), verticalAlignment = Alignment.CenterVertically) {
            Image(
                painter = painterResource(UiR.drawable.taki_avatar),
                contentDescription = "联系人头像",
                modifier = Modifier.size(37.4.dp).clip(CircleShape).border(1.1.dp, Color.White.copy(alpha = 0.85f), CircleShape),
                contentScale = ContentScale.Crop
            )
            Spacer(Modifier.width(11.dp))
            Column {
                Text(contactName, color = MaterialTheme.colorScheme.onSurface, fontSize = 14.sp, fontWeight = FontWeight.SemiBold, maxLines = 1, overflow = TextOverflow.Ellipsis)
                Spacer(Modifier.height(2.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(Modifier.size(6.dp).clip(CircleShape).background(if (statusText == "在线") Color(0xFF28623C) else MaterialTheme.colorScheme.onSurfaceVariant))
                    Spacer(Modifier.width(4.dp))
                    Text(statusText, color = MaterialTheme.colorScheme.onSurfaceVariant, fontSize = 10.sp, maxLines = 1, overflow = TextOverflow.Ellipsis)
                }
            }
        }
    }
}

@Composable
private fun ActionsCard(
    bgDark: Boolean,
    bgBitmap: ImageBitmap,
    bgScreenSize: IntSize,
    isDarkMode: Boolean,
    onToggleTheme: () -> Unit,
    onNavigateToSettings: () -> Unit,
    onReconnect: () -> Unit
) {
    val shape = RoundedCornerShape(29.dp)
    val reportAnchor = LocalThemeRevealAnchor.current
    LiquidGlassContainer(bgDark, bgBitmap, bgScreenSize, shape, Modifier.width(138.dp).height(58.dp)) {
        Box(Modifier.matchParentSize().border(1.dp, Color.White.copy(alpha = if (bgDark) 0.23f else 0.62f), shape))
        Row(Modifier.matchParentSize(), horizontalArrangement = Arrangement.SpaceEvenly, verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.size(44.dp).clip(CircleShape).clickable(onClick = onToggleTheme).onGloballyPositioned { reportAnchor?.invoke(it.boundsInRoot().center) }, contentAlignment = Alignment.Center) {
                Icon(if (isDarkMode) Icons.Filled.LightMode else Icons.Filled.DarkMode, if (isDarkMode) "切换日间模式" else "切换夜间模式", tint = MaterialTheme.colorScheme.onSurface, modifier = Modifier.size(20.dp))
            }
            Box(Modifier.size(44.dp).clip(CircleShape).clickable(onClick = onReconnect), contentAlignment = Alignment.Center) {
                Icon(Icons.Filled.Refresh, "重新连接", tint = MaterialTheme.colorScheme.onSurface, modifier = Modifier.size(20.dp))
            }
            Box(Modifier.size(44.dp).clip(CircleShape).clickable(onClick = onNavigateToSettings), contentAlignment = Alignment.Center) {
                Icon(Icons.Filled.Settings, "设置", tint = MaterialTheme.colorScheme.onSurface, modifier = Modifier.size(20.dp))
            }
        }
    }
}
