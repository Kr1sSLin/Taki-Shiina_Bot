package com.krisslin.androidaiassistant.feature.settings

import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.os.Build
import android.provider.Settings
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material.icons.outlined.DarkMode
import androidx.compose.material.icons.outlined.LightMode
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.draw.scale
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.app.NotificationManagerCompat
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import com.krisslin.androidaiassistant.core.ui.GlassSurface
import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiGlassDialog
import com.krisslin.androidaiassistant.core.ui.isTakiDarkTheme
import com.krisslin.androidaiassistant.core.ui.theme.ThemeMode

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsRoute(
    versionName: String,
    viewModel: SettingsViewModel = hiltViewModel(),
    bottomNavPadding: Dp = 0.dp,
    onBack: () -> Unit = {},
    onNavigateToWeather: () -> Unit = {},
    onNavigateToServer: () -> Unit = {},
    onNavigateToNotificationCenter: () -> Unit = {}
) {
    val state by viewModel.uiState.collectAsState()
    var showThemeDialog by remember { mutableStateOf(false) }
    var showClearConfirm by remember { mutableStateOf(false) }
    var showAbout by remember { mutableStateOf(false) }

    Scaffold(
        containerColor = Color.Transparent,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = Color.Transparent,
                    scrolledContainerColor = Color.Transparent
                ),
                title = { Text("设置", fontWeight = FontWeight.Bold) },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = "返回"
                        )
                    }
                }
            )
        }
    ) { padding ->
        Column(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
                .verticalScroll(rememberScrollState())
                .padding(start = 20.dp, end = 20.dp, top = 12.dp, bottom = 18.dp + bottomNavPadding),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            SettingsGroupCard {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text(
                        "外观与显示",
                        modifier = Modifier.clickable { showThemeDialog = true },
                        style = MaterialTheme.typography.titleSmall,
                        fontWeight = FontWeight.Bold
                    )
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.spacedBy(8.dp)
                    ) {
                        ThemeChoice(ThemeMode.SYSTEM, state.themeMode, { viewModel.setThemeMode(it) }, Modifier.weight(1.1f))
                        ThemeChoice(ThemeMode.LIGHT, state.themeMode, { viewModel.setThemeMode(it) }, Modifier.weight(1f))
                        ThemeChoice(ThemeMode.DARK, state.themeMode, { viewModel.setThemeMode(it) }, Modifier.weight(1f))
                    }
                }
            }
            SettingsGroupCard(navRows = true) {
                SettingsNavRow(label = "天气城市", value = state.cityInput, onClick = onNavigateToWeather)
                HorizontalDivider(
                    modifier = Modifier.padding(horizontal = 20.dp),
                    color = MaterialTheme.colorScheme.outline.copy(alpha = 0.24f)
                )
                SettingsNavRow(label = "服务器域名", value = state.serverDomain, onClick = onNavigateToServer)
                HorizontalDivider(
                    modifier = Modifier.padding(horizontal = 20.dp),
                    color = MaterialTheme.colorScheme.outline.copy(alpha = 0.24f)
                )
                SettingsNavRow(label = "通知中心", value = "查看通知", badgeCount = state.unreadNotificationCount, onClick = onNavigateToNotificationCenter)
            }
            SettingsGroupCard {
                Column(Modifier.fillMaxWidth().padding(horizontal = 20.dp, vertical = 16.dp)) {
                    Text("通知与打扰", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                    Spacer(Modifier.height(4.dp))
                    NotificationSwitch()
                }
            }
            SettingsGroupCard(navRows = true) {
                SettingsNavRow(label = "关于 Taki", value = "版本信息", onClick = { showAbout = true })
            }
            SettingsGroupCard {
                Row(
                    Modifier.fillMaxWidth().padding(horizontal = 20.dp, vertical = 14.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Column(Modifier.weight(1f)) {
                        Text("主动消息", style = MaterialTheme.typography.bodyLarge, fontWeight = FontWeight.SemiBold)
                        Spacer(Modifier.height(2.dp))
                        Text(
                            "关闭后停止新调度，不清零已有配额；开启也不会补发错过的消息。",
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant
                        )
                    }
                    Switch(
                        modifier = Modifier.scale(SwitchScale),
                        checked = state.proactiveEnabled == true,
                        enabled = state.proactiveEnabled != null && !state.proactiveSaving,
                        onCheckedChange = viewModel::setProactive
                    )
                }
                if (state.proactiveEnabled == null || state.proactiveMessage != null) {
                    Text(
                        state.proactiveMessage ?: "正在读取服务端设置",
                        modifier = Modifier.padding(start = 20.dp, end = 20.dp, bottom = 10.dp),
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            SettingsGroupCard {
                Row(
                    Modifier
                        .fillMaxWidth()
                        .height(54.dp)
                        .clickable { showClearConfirm = true }
                        .padding(horizontal = 20.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text(
                        "清空会话记录",
                        style = MaterialTheme.typography.bodyLarge,
                        fontWeight = FontWeight.SemiBold,
                        color = MaterialTheme.colorScheme.error
                    )
                }
            }
            Box(modifier = Modifier.fillMaxWidth(), contentAlignment = Alignment.CenterEnd) {
                PillButton(text = "完成", primary = true, onClick = onBack)
            }
        }
    }

    if (showAbout) {
        TakiGlassDialog(
            onDismissRequest = { showAbout = false },
            title = "关于 Taki",
            actions = {
                PillButton(text = "关闭", primary = true) { showAbout = false }
            }
        ) {
            Text("版本 $versionName", style = MaterialTheme.typography.bodyMedium)
        }
    }

    if (showThemeDialog) {
        TakiGlassDialog(
            onDismissRequest = { showThemeDialog = false },
            title = "主题模式",
            actions = {
                PillButton("取消") { showThemeDialog = false }
            }
        ) {
            Column {
                ThemeMode.values().forEach { mode ->
                    Row(
                        modifier = Modifier
                            .fillMaxWidth()
                            .clip(RoundedCornerShape(12.dp))
                            .clickable {
                                viewModel.setThemeMode(mode)
                                showThemeDialog = false
                            }
                            .padding(vertical = 6.dp, horizontal = 4.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        RadioButton(
                            selected = mode == state.themeMode,
                            onClick = {
                                viewModel.setThemeMode(mode)
                                showThemeDialog = false
                            }
                        )
                        Spacer(modifier = Modifier.width(8.dp))
                        if (mode == ThemeMode.SYSTEM) {
                            Text(text = mode.label(), style = MaterialTheme.typography.bodyLarge)
                        } else {
                            Icon(
                                if (mode == ThemeMode.LIGHT) Icons.Outlined.LightMode else Icons.Outlined.DarkMode,
                                contentDescription = mode.label()
                            )
                            Spacer(modifier = Modifier.width(8.dp))
                            Text(text = mode.label(), style = MaterialTheme.typography.bodyMedium)
                        }
                    }
                }
            }
        }
    }

    if (showClearConfirm) {
        TakiGlassDialog(
            onDismissRequest = { showClearConfirm = false },
            title = "清空会话记录",
            actions = {
                PillButton("取消") { showClearConfirm = false }
                PillButton("清空", destructive = true) {
                    showClearConfirm = false
                    viewModel.clearConversation()
                }
            }
        ) {
            Text("仅清空本地聊天记录，不影响登录状态。是否继续？", style = MaterialTheme.typography.bodyMedium)
        }
    }
}

@Composable
private fun SettingsGroupCard(navRows: Boolean = false, content: @Composable () -> Unit) {
    GlassSurface(
        shape = RoundedCornerShape(24.dp),
        modifier = Modifier.fillMaxWidth()
    ) {
        Column(Modifier.padding(vertical = if (navRows) 6.dp else 0.dp)) { content() }
    }
}

private const val SwitchScale = 0.84f

@Composable
private fun SettingsNavRow(
    label: String,
    value: String = "",
    badgeCount: Int = 0,
    onClick: () -> Unit
) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .height(50.dp)
            .clickable(onClick = onClick)
            .padding(horizontal = 20.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Text(
            text = label,
            style = MaterialTheme.typography.bodyLarge.copy(fontSize = 15.sp),
            fontWeight = FontWeight.Medium,
            color = MaterialTheme.colorScheme.onSurface
        )
        Spacer(modifier = Modifier.width(12.dp))
        Row(
            modifier = Modifier.weight(1f),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.End
        ) {
            if (badgeCount > 0) {
                Box(
                    modifier = Modifier
                        .background(MaterialTheme.colorScheme.error, CircleShape)
                        .padding(horizontal = 7.dp, vertical = 1.dp)
                ) {
                    Text(
                        text = badgeCount.toString(),
                        style = MaterialTheme.typography.labelSmall,
                        fontWeight = FontWeight.Bold,
                        color = MaterialTheme.colorScheme.onError
                    )
                }
                Spacer(modifier = Modifier.width(6.dp))
            } else if (value.isNotBlank()) {
                Text(
                    text = value,
                    modifier = Modifier.weight(1f, fill = false),
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                    maxLines = 1,
                    overflow = TextOverflow.Ellipsis
                )
                Spacer(modifier = Modifier.width(4.dp))
            }
            Icon(
                imageVector = Icons.AutoMirrored.Filled.KeyboardArrowRight,
                contentDescription = null,
                tint = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(18.dp)
            )
        }
    }
}

@Composable
private fun ThemeChoice(
    mode: ThemeMode,
    selected: ThemeMode,
    onSelect: (ThemeMode) -> Unit,
    modifier: Modifier = Modifier
) {
    val isSelected = mode == selected
    val dark = isTakiDarkTheme()
    val pillShape = RoundedCornerShape(18.dp)
    Box(
        modifier = modifier
            .height(40.dp)
            .clip(pillShape)
            .background(
                if (isSelected) MaterialTheme.colorScheme.primary
                else if (dark) Color.White.copy(alpha = 0.08f) else Color.White.copy(alpha = 0.52f)
            )
            .border(
                width = 1.dp,
                color = if (isSelected) Color.White.copy(alpha = 0.36f)
                else MaterialTheme.colorScheme.outline.copy(alpha = 0.30f),
                shape = pillShape
            )
            .clickable { onSelect(mode) },
        contentAlignment = Alignment.Center
    ) {
        val fgColor = if (isSelected) MaterialTheme.colorScheme.onPrimary else MaterialTheme.colorScheme.onSurface
        when (mode) {
            ThemeMode.SYSTEM -> Text(
                "跟随系统",
                style = MaterialTheme.typography.labelMedium,
                fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Medium,
                color = fgColor
            )
            ThemeMode.LIGHT -> Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                Icon(Icons.Outlined.LightMode, contentDescription = "日间模式", tint = fgColor, modifier = Modifier.size(16.dp))
                Text("日间", style = MaterialTheme.typography.labelMedium, fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Medium, color = fgColor)
            }
            ThemeMode.DARK -> Row(verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(4.dp)) {
                Icon(Icons.Outlined.DarkMode, contentDescription = "夜间模式", tint = fgColor, modifier = Modifier.size(16.dp))
                Text("夜间", style = MaterialTheme.typography.labelMedium, fontWeight = if (isSelected) FontWeight.Bold else FontWeight.Medium, color = fgColor)
            }
        }
    }
}

@Composable
private fun NotificationSwitch() {
    val context = LocalContext.current
    val owner = LocalLifecycleOwner.current
    fun isEnabled(): Boolean {
        val manager = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        val channel = manager.getNotificationChannel("chat_messages")
        return NotificationManagerCompat.from(context).areNotificationsEnabled() &&
            (channel == null || channel.importance != NotificationManager.IMPORTANCE_NONE)
    }
    var enabled by remember { mutableStateOf(isEnabled()) }
    DisposableEffect(owner) {
        val observer = LifecycleEventObserver { _, event -> if (event == Lifecycle.Event.ON_RESUME) enabled = isEnabled() }
        owner.lifecycle.addObserver(observer)
        onDispose { owner.lifecycle.removeObserver(observer) }
    }
    Row(
        Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Text("消息通知", style = MaterialTheme.typography.bodyLarge.copy(fontSize = 15.sp))
        Switch(
            modifier = Modifier.scale(SwitchScale),
            checked = enabled,
            onCheckedChange = {
                val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && NotificationManagerCompat.from(context).areNotificationsEnabled()) {
                    Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_CHANNEL_ID, "chat_messages")
                } else Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                context.startActivity(intent.putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName))
            }
        )
    }
}
