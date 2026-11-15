package com.krisslin.androidaiassistant.feature.settings

import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiDialogShape
import androidx.compose.ui.unit.sp
import androidx.compose.ui.draw.scale
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.automirrored.filled.KeyboardArrowRight
import androidx.compose.material.icons.outlined.DarkMode
import androidx.compose.material.icons.outlined.LightMode
import androidx.compose.material.icons.outlined.Delete
import androidx.compose.material.icons.outlined.LocationOn
import androidx.compose.material.icons.outlined.Notifications
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Switch
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalLifecycleOwner
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.core.app.NotificationManagerCompat
import android.app.NotificationManager
import android.content.Context
import android.content.Intent
import android.os.Build
import android.provider.Settings
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import com.krisslin.androidaiassistant.core.ui.theme.ThemeMode

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun SettingsRoute(
    versionName: String,
    viewModel: SettingsViewModel = hiltViewModel(),
    onBack: () -> Unit = {},
    onNavigateToWeather: () -> Unit = {},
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
                colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent, scrolledContainerColor = Color.Transparent),
                title = { Text("设置") },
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
            modifier = Modifier.fillMaxSize().padding(padding).verticalScroll(rememberScrollState()).padding(horizontal = 20.dp, vertical = 12.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp)
        ) {
            SettingsGroupCard {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("外观与显示", modifier = Modifier.clickable { showThemeDialog = true }, style = MaterialTheme.typography.titleSmall)
                    Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        ThemeChoice(ThemeMode.SYSTEM, state.themeMode, { viewModel.setThemeMode(it) }, Modifier.width(94.dp))
                        ThemeChoice(ThemeMode.LIGHT, state.themeMode, { viewModel.setThemeMode(it) }, Modifier.width(84.dp))
                        ThemeChoice(ThemeMode.DARK, state.themeMode, { viewModel.setThemeMode(it) }, Modifier.width(84.dp))
                    }
                }
            }
            SettingsGroupCard(navRows = true) {
                SettingsNavRow(label = "天气城市", value = state.cityInput, onClick = onNavigateToWeather)
                SettingsNavRow(label = "通知中心", value = "查看通知", badgeCount = state.unreadNotificationCount, onClick = onNavigateToNotificationCenter)
            }
            SettingsGroupCard {
                Column(Modifier.fillMaxWidth().padding(horizontal = 20.dp, vertical = 16.dp)) {
                    Text("通知与打扰", style = MaterialTheme.typography.titleSmall)
                    NotificationSwitch()
                }
            }
            SettingsGroupCard(navRows = true) {
                SettingsNavRow(label = "关于 Taki", value = "版本信息", onClick = { showAbout = true })
            }
            SettingsGroupCard {
                Row(Modifier.fillMaxWidth().padding(horizontal = 20.dp, vertical = 14.dp), verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("主动消息", style = MaterialTheme.typography.bodyLarge)
                        Text("关闭后停止新调度，不清零已有配额；开启也不会补发错过的消息。", style = MaterialTheme.typography.bodySmall)
                    }
                    Switch(modifier = Modifier.scale(SwitchScale), checked = state.proactiveEnabled == true, enabled = state.proactiveEnabled != null && !state.proactiveSaving, onCheckedChange = viewModel::setProactive)
                }
                if (state.proactiveEnabled == null || state.proactiveMessage != null) {
                    Text(state.proactiveMessage ?: "正在读取服务端设置", modifier = Modifier.padding(horizontal = 20.dp, vertical = 4.dp), style = MaterialTheme.typography.bodySmall)
                }
            }
            SettingsGroupCard {
                Row(Modifier.fillMaxWidth().height(56.dp).clickable { showClearConfirm = true }.padding(horizontal = 20.dp), verticalAlignment = Alignment.CenterVertically) {
                    Text("清空会话记录", style = MaterialTheme.typography.bodyLarge, color = MaterialTheme.colorScheme.error)
                }
            }
            TextButton(onClick = onBack, modifier = Modifier.align(Alignment.End).background(MaterialTheme.colorScheme.primaryContainer, CircleShape)) { Text("完成") }
        }
    }

    if (showAbout) {
        AlertDialog(onDismissRequest = { showAbout = false }, title = { Text("关于 Taki") }, text = { Text("版本 $versionName") },
            confirmButton = { TextButton(onClick = { showAbout = false }) { Text("关闭") } })
    }

    if (showThemeDialog) {
        AlertDialog(
            onDismissRequest = { showThemeDialog = false },
            title = { Text("主题模式") },
            text = {
                Column {
                    ThemeMode.values().forEach { mode ->
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clickable {
                                    viewModel.setThemeMode(mode)
                                    showThemeDialog = false
                                }
                                .padding(vertical = 8.dp),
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
                            if (mode == ThemeMode.SYSTEM) Text(text = mode.label(), style = MaterialTheme.typography.bodyLarge)
                            else Icon(if (mode == ThemeMode.LIGHT) Icons.Outlined.LightMode else Icons.Outlined.DarkMode, contentDescription = mode.label())
                        }
                    }
                }
            },
            shape = TakiDialogShape,
            containerColor = MaterialTheme.colorScheme.surface,
            confirmButton = {
                Row(Modifier.fillMaxWidth()) { PillButton("取消") { showThemeDialog = false } }
            }
        )
    }

    if (showClearConfirm) {
        AlertDialog(
            onDismissRequest = { showClearConfirm = false },
            title = { Text("清空会话记录") },
            text = { Text("仅清空本地聊天记录，不影响登录状态。是否继续？") },
            shape = TakiDialogShape,
            containerColor = MaterialTheme.colorScheme.surface,
            confirmButton = {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    PillButton("取消") { showClearConfirm = false }
                    PillButton("清空") {
                        showClearConfirm = false
                        viewModel.clearConversation()
                    }
                }
            }
        )
    }
}

@Composable
private fun SettingsGroupCard(navRows: Boolean = false, content: @Composable () -> Unit) {
    // 设计稿：卡片圆角 24；导航行卡片上下留白 12
    Card(
        modifier = Modifier.fillMaxWidth(),
        shape = RoundedCornerShape(24.dp),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.96f))
    ) {
        Column(Modifier.padding(vertical = if (navRows) 12.dp else 0.dp)) { content() }
    }
}

// 设计稿开关 44×24，Material 默认 52×32
private const val SwitchScale = 0.82f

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
            .height(48.dp)
            .clickable(onClick = onClick)
            .padding(horizontal = 20.dp),
        verticalAlignment = Alignment.CenterVertically,
        horizontalArrangement = Arrangement.SpaceBetween
    ) {
        Text(text = label, style = MaterialTheme.typography.bodyLarge.copy(fontSize = 15.sp), color = MaterialTheme.colorScheme.onSurface)
        Row(verticalAlignment = Alignment.CenterVertically) {
            if (badgeCount > 0) {
                Box(
                    modifier = Modifier
                        .background(MaterialTheme.colorScheme.error, CircleShape)
                        .padding(horizontal = 7.dp, vertical = 1.dp)
                ) {
                    Text(
                        text = badgeCount.toString(),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onError
                    )
                }
                Spacer(modifier = Modifier.width(6.dp))
            } else if (value.isNotBlank()) {
                Text(
                    text = value,
                    style = MaterialTheme.typography.bodyMedium,
                    color = MaterialTheme.colorScheme.onSurfaceVariant
                )
                Spacer(modifier = Modifier.width(2.dp))
            }
            Icon(
                imageVector = Icons.AutoMirrored.Filled.KeyboardArrowRight,
                contentDescription = null,
                tint = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(16.dp)
            )
        }
    }
}

@Composable
private fun ThemeChoice(mode: ThemeMode, selected: ThemeMode, onSelect: (ThemeMode) -> Unit, modifier: Modifier = Modifier) {
    Box(modifier.height(36.dp).background(if (mode == selected) MaterialTheme.colorScheme.primaryContainer else MaterialTheme.colorScheme.surfaceVariant, CircleShape)
        .clickable { onSelect(mode) }, contentAlignment = Alignment.Center) {
        when (mode) {
            ThemeMode.SYSTEM -> Text("跟随系统", style = MaterialTheme.typography.labelSmall)
            ThemeMode.LIGHT -> Icon(Icons.Outlined.LightMode, contentDescription = "日间模式", modifier = Modifier.size(20.dp))
            ThemeMode.DARK -> Icon(Icons.Outlined.DarkMode, contentDescription = "夜间模式", modifier = Modifier.size(20.dp))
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
        return NotificationManagerCompat.from(context).areNotificationsEnabled() && (channel == null || channel.importance != NotificationManager.IMPORTANCE_NONE)
    }
    var enabled by remember { mutableStateOf(isEnabled()) }
    DisposableEffect(owner) {
        val observer = LifecycleEventObserver { _, event -> if (event == Lifecycle.Event.ON_RESUME) enabled = isEnabled() }
        owner.lifecycle.addObserver(observer)
        onDispose { owner.lifecycle.removeObserver(observer) }
    }
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.SpaceBetween) {
        Text("消息通知", style = MaterialTheme.typography.bodyLarge.copy(fontSize = 15.sp))
        Switch(modifier = Modifier.scale(SwitchScale), checked = enabled, onCheckedChange = {
            val intent = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && NotificationManagerCompat.from(context).areNotificationsEnabled()) {
                Intent(Settings.ACTION_CHANNEL_NOTIFICATION_SETTINGS).putExtra(Settings.EXTRA_CHANNEL_ID, "chat_messages")
            } else Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
            context.startActivity(intent.putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName))
        })
    }
}
