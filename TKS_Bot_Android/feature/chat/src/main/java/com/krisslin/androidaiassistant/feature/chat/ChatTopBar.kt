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
import androidx.compose.ui.graphics.graphicsLayer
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
    Column(
        modifier = modifier
            .fillMaxWidth()
            .padding(start = 20.dp, end = 20.dp, top = 14.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp)
    ) {
        BoxWithConstraints(Modifier.fillMaxWidth()) {
            val contactWidth = minOf(182.dp, maxWidth - 146.dp)
            Row(
                Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                ContactCard(
                    bgDark = bgDark,
                    bgBitmap = bgBitmap,
                    bgScreenSize = bgScreenSize,
                    contactName = contactName,
                    statusText = statusText,
                    onClick = onNavigateToProfile,
                    modifier = Modifier.width(contactWidth)
                )
                ActionsCard(
                    bgDark = bgDark,
                    bgBitmap = bgBitmap,
                    bgScreenSize = bgScreenSize,
                    isDarkMode = isDarkMode,
                    onToggleTheme = onToggleTheme,
                    onNavigateToSettings = onNavigateToSettings,
                    onReconnect = onReconnect
                )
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
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    val shape = RoundedCornerShape(25.dp)
    val dotColor = when (statusText) {
        "在线" -> if (bgDark) Color(0xFF5CD695) else Color(0xFF238654)
        "连接中..." -> if (bgDark) Color(0xFFF2B949) else Color(0xFFD48B17)
        else -> if (bgDark) Color(0xFFFF7382) else Color(0xFFD64252)
    }
    LiquidGlassContainer(
        bgDark = bgDark,
        bgBitmap = bgBitmap,
        bgScreenSize = bgScreenSize,
        shape = shape,
        modifier = modifier
            .height(50.dp)
            .graphicsLayer {
                shadowElevation = 7.dp.toPx()
                this.shape = shape
                ambientShadowColor = if (bgDark) Color.Black.copy(alpha = 0.34f) else Color(0xFF3E266C).copy(alpha = 0.14f)
                spotShadowColor = if (bgDark) Color.Black.copy(alpha = 0.44f) else Color(0xFF3E266C).copy(alpha = 0.20f)
            }
            .clip(shape)
            .clickable(onClick = onClick)
    ) {
        Row(
            Modifier
                .matchParentSize()
                .padding(start = 6.dp, end = 10.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Image(
                painter = painterResource(UiR.drawable.taki_avatar),
                contentDescription = "联系人头像",
                modifier = Modifier
                    .size(38.dp)
                    .clip(CircleShape)
                    .border(1.4.dp, Color.White.copy(alpha = 0.88f), CircleShape),
                contentScale = ContentScale.Crop
            )
            Spacer(Modifier.width(10.dp))
            Column {
                Text(
                    contactName,
                    color = MaterialTheme.colorScheme.onSurface,
                    fontSize = 14.sp,
                    fontWeight = FontWeight.Bold,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
                Spacer(Modifier.height(1.dp))
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(
                        modifier = Modifier.size(11.dp),
                        contentAlignment = Alignment.Center
                    ) {
                        Box(
                            Modifier
                                .size(11.dp)
                                .clip(CircleShape)
                                .background(dotColor.copy(alpha = 0.24f))
                        )
                        Box(
                            Modifier
                                .size(6.5.dp)
                                .clip(CircleShape)
                                .background(dotColor)
                        )
                    }
                    Spacer(Modifier.width(4.dp))
                    Text(
                        statusText,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        fontSize = 11.sp,
                        fontWeight = FontWeight.Medium,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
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
    val shape = RoundedCornerShape(26.dp)
    val reportAnchor = LocalThemeRevealAnchor.current
    LiquidGlassContainer(
        bgDark = bgDark,
        bgBitmap = bgBitmap,
        bgScreenSize = bgScreenSize,
        shape = shape,
        modifier = Modifier
            .width(138.dp)
            .height(52.dp)
            .graphicsLayer {
                shadowElevation = 7.dp.toPx()
                this.shape = shape
                ambientShadowColor = if (bgDark) Color.Black.copy(alpha = 0.34f) else Color(0xFF3E266C).copy(alpha = 0.14f)
                spotShadowColor = if (bgDark) Color.Black.copy(alpha = 0.44f) else Color(0xFF3E266C).copy(alpha = 0.20f)
            }
            .clip(shape)
    ) {
        Row(
            Modifier.matchParentSize(),
            horizontalArrangement = Arrangement.SpaceEvenly,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Box(
                Modifier
                    .size(44.dp)
                    .clip(CircleShape)
                    .clickable(onClick = onToggleTheme)
                    .onGloballyPositioned { reportAnchor?.invoke(it.boundsInRoot().center) },
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    if (isDarkMode) Icons.Filled.LightMode else Icons.Filled.DarkMode,
                    if (isDarkMode) "切换日间模式" else "切换夜间模式",
                    tint = MaterialTheme.colorScheme.onSurface,
                    modifier = Modifier.size(20.dp)
                )
            }
            Box(
                Modifier
                    .size(44.dp)
                    .clip(CircleShape)
                    .clickable(onClick = onReconnect),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    Icons.Filled.Refresh,
                    "重新连接",
                    tint = MaterialTheme.colorScheme.onSurface,
                    modifier = Modifier.size(20.dp)
                )
            }
            Box(
                Modifier
                    .size(44.dp)
                    .clip(CircleShape)
                    .clickable(onClick = onNavigateToSettings),
                contentAlignment = Alignment.Center
            ) {
                Icon(
                    Icons.Filled.Settings,
                    "设置",
                    tint = MaterialTheme.colorScheme.onSurface,
                    modifier = Modifier.size(20.dp)
                )
            }
        }
    }
}
