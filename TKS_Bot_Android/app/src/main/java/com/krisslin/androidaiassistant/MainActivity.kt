package com.krisslin.androidaiassistant

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.view.ViewTreeObserver
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.core.Spring
import androidx.compose.animation.core.animateDpAsState
import androidx.compose.animation.core.spring
import androidx.compose.animation.core.tween
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.animation.slideInVertically
import androidx.compose.animation.slideOutVertically
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.ime
import androidx.compose.foundation.layout.navigationBarsPadding
import androidx.compose.foundation.layout.offset
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Notifications
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Star
import androidx.compose.material.icons.outlined.Notifications
import androidx.compose.material.icons.outlined.Settings
import androidx.compose.material.icons.outlined.Star
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Fill
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalView
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.tooling.preview.Preview
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.fragment.app.FragmentActivity
import androidx.hilt.navigation.compose.hiltViewModel
import androidx.lifecycle.DefaultLifecycleObserver
import androidx.lifecycle.LifecycleOwner
import com.krisslin.androidaiassistant.core.network.auth.TokenState
import com.krisslin.androidaiassistant.core.push.AppNotifier
import com.krisslin.androidaiassistant.core.ui.GlassSurface
import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiBackground
import com.krisslin.androidaiassistant.core.ui.TakiGlassDialog
import com.krisslin.androidaiassistant.core.ui.theme.ThemeMode
import com.krisslin.androidaiassistant.core.ui.theme.ThemeRevealContainer
import com.krisslin.androidaiassistant.feature.auth.AuthRoute
import com.krisslin.androidaiassistant.feature.chat.ChatRoute
import com.krisslin.androidaiassistant.feature.history.NotificationCenterRoute
import com.krisslin.androidaiassistant.feature.profile.MakeupCardRoute
import com.krisslin.androidaiassistant.feature.profile.PointsHistoryRoute
import com.krisslin.androidaiassistant.feature.profile.ProfileRoute
import com.krisslin.androidaiassistant.feature.settings.ServerSettingsRoute
import com.krisslin.androidaiassistant.feature.settings.SettingsRoute
import com.krisslin.androidaiassistant.feature.settings.ThemePreferenceStore
import com.krisslin.androidaiassistant.feature.settings.WeatherSettingsRoute
import com.krisslin.androidaiassistant.service.WebSocketService
import dagger.hilt.android.AndroidEntryPoint
import javax.inject.Inject

@AndroidEntryPoint
class MainActivity : FragmentActivity() {

    private var serviceIntent: Intent? = null
    private var notificationMessageId by mutableStateOf<String?>(null)

    @Inject
    lateinit var appNotifier: AppNotifier

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        notificationMessageId = intent?.getStringExtra("notification_message_id")

        // App 回到前台即清除消息类通知（聊天/问候/错误/提醒），
        // 已读消息不再残留通知栏
        lifecycle.addObserver(object : DefaultLifecycleObserver {
            override fun onStart(owner: LifecycleOwner) {
                appNotifier.setAppForeground(true)
                appNotifier.dismissAll()
            }
            override fun onStop(owner: LifecycleOwner) {
                appNotifier.setAppForeground(false)
            }
        })

        // 启动WebSocket前台服务
        serviceIntent = Intent(this, WebSocketService::class.java).apply {
            action = WebSocketService.ACTION_START
        }
        startService(serviceIntent)
        requestNotificationPermissionIfNeeded()
        requestIgnoreBatteryOptimizationIfNeeded()

        setContent {
            val themeStore = remember { ThemePreferenceStore(this) }
            val darkThemeDetected = androidx.compose.foundation.isSystemInDarkTheme()
            val themeMode = themeStore.themeMode
            ThemeRevealContainer(
                themeMode = themeMode,
                targetDark = when (themeMode) {
                    ThemeMode.SYSTEM -> darkThemeDetected
                    ThemeMode.LIGHT -> false
                    ThemeMode.DARK -> true
                }
            ) { effectiveDark ->
                TakiBackground(isDark = effectiveDark) {
                    Surface(color = Color.Transparent, contentColor = MaterialTheme.colorScheme.onBackground) {
                        AppRoot(
                            isDarkMode = effectiveDark,
                            targetMessageId = notificationMessageId,
                            onToggleTheme = {
                                val nextMode = if (effectiveDark) ThemeMode.LIGHT else ThemeMode.DARK
                                themeStore.updateThemeMode(nextMode)
                            }
                        )
                    }
                }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        notificationMessageId = intent.getStringExtra("notification_message_id")
    }

    override fun onDestroy() {
        super.onDestroy()
        // 不停止Service，让其独立运行以保持后台连接
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.TIRAMISU) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) {
            return
        }
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1001)
    }

    private fun requestIgnoreBatteryOptimizationIfNeeded() {
        if (android.os.Build.VERSION.SDK_INT < android.os.Build.VERSION_CODES.M) return
        val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) return

        val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
            data = Uri.parse("package:$packageName")
        }
        startActivity(intent)
    }
}

private val PrimaryNavPages = listOf(
    MainPage.CHAT,
    MainPage.PROFILE,
    MainPage.NOTIFICATION_CENTER,
    MainPage.SETTINGS
)

@Composable
private fun rememberIsImeVisible(): Boolean {
    val density = LocalDensity.current
    val composeImeVisible = WindowInsets.ime.getBottom(density) > 0
    val view = LocalView.current
    var rootImeVisible by remember { mutableStateOf(false) }
    DisposableEffect(view) {
        val listener = ViewTreeObserver.OnGlobalLayoutListener {
            rootImeVisible = ViewCompat.getRootWindowInsets(view)
                ?.isVisible(WindowInsetsCompat.Type.ime()) == true
        }
        view.viewTreeObserver.addOnGlobalLayoutListener(listener)
        listener.onGlobalLayout()
        onDispose {
            view.viewTreeObserver.removeOnGlobalLayoutListener(listener)
        }
    }
    return composeImeVisible || rootImeVisible
}

@Composable
private fun AppRoot(
    isDarkMode: Boolean,
    targetMessageId: String? = null,
    onToggleTheme: () -> Unit
) {
    val mainViewModel: MainViewModel = hiltViewModel()
    val tokenState by mainViewModel.tokenState.collectAsState()
    var mainPage by rememberSaveable { mutableStateOf(MainPage.CHAT) }
    var notificationBackTarget by rememberSaveable { mutableStateOf(MainPage.CHAT) }
    val pageStateHolder = rememberSaveableStateHolder()

    LaunchedEffect(tokenState) {
        if (tokenState is TokenState.Unauthenticated) {
            mainPage = MainPage.CHAT
            notificationBackTarget = MainPage.CHAT
        }
    }
    LaunchedEffect(targetMessageId) {
        if (targetMessageId != null) mainPage = MainPage.CHAT
    }

    val isPrimaryPage = mainPage in PrimaryNavPages
    val isImeVisible = rememberIsImeVisible()
    val showBottomNav = tokenState is TokenState.Authenticated && isPrimaryPage && !isImeVisible
    val bottomNavPadding by animateDpAsState(
        targetValue = if (showBottomNav) 76.dp else 0.dp,
        animationSpec = tween(durationMillis = 220),
        label = "bottomNavPadding"
    )

    when (tokenState) {
        is TokenState.Unauthenticated -> AuthRoute()
        is TokenState.Authenticated -> Box(modifier = Modifier.fillMaxSize()) {
            when (mainPage) {
                MainPage.CHAT -> pageStateHolder.SaveableStateProvider(MainPage.CHAT) {
                    ChatRoute(
                        targetMessageId = targetMessageId,
                        isDarkMode = isDarkMode,
                        bottomNavPadding = bottomNavPadding,
                        onToggleTheme = onToggleTheme,
                        onNavigateToSettings = { mainPage = MainPage.SETTINGS },
                        onNavigateToProfile = { mainPage = MainPage.PROFILE }
                    )
                }
                MainPage.PROFILE -> pageStateHolder.SaveableStateProvider(MainPage.PROFILE) {
                    BackHandler { mainPage = MainPage.CHAT }
                    ProfileRoute(
                        onBack = { mainPage = MainPage.CHAT },
                        onNavigateToHistory = { mainPage = MainPage.POINTS_HISTORY },
                        onNavigateToMakeupCard = { mainPage = MainPage.MAKEUP_CARD },
                        bottomNavPadding = bottomNavPadding
                    )
                }
                MainPage.POINTS_HISTORY -> pageStateHolder.SaveableStateProvider(MainPage.POINTS_HISTORY) {
                    BackHandler { mainPage = MainPage.PROFILE }
                    PointsHistoryRoute(onBack = { mainPage = MainPage.PROFILE })
                }
                MainPage.MAKEUP_CARD -> pageStateHolder.SaveableStateProvider(MainPage.MAKEUP_CARD) {
                    BackHandler { mainPage = MainPage.PROFILE }
                    MakeupCardRoute(onBack = { mainPage = MainPage.PROFILE })
                }
                MainPage.SETTINGS -> pageStateHolder.SaveableStateProvider(MainPage.SETTINGS) {
                    BackHandler { mainPage = MainPage.CHAT }
                    SettingsRoute(
                        versionName = BuildConfig.VERSION_NAME,
                        bottomNavPadding = bottomNavPadding,
                        onBack = { mainPage = MainPage.CHAT },
                        onNavigateToWeather = { mainPage = MainPage.WEATHER_SETTINGS },
                        onNavigateToServer = { mainPage = MainPage.SERVER_SETTINGS },
                        onNavigateToNotificationCenter = {
                            notificationBackTarget = MainPage.SETTINGS
                            mainPage = MainPage.NOTIFICATION_CENTER
                        }
                    )
                }
                MainPage.NOTIFICATION_CENTER -> pageStateHolder.SaveableStateProvider(MainPage.NOTIFICATION_CENTER) {
                    BackHandler { mainPage = notificationBackTarget }
                    NotificationCenterRoute(
                        bottomNavPadding = bottomNavPadding,
                        onBack = { mainPage = notificationBackTarget }
                    )
                }
                MainPage.WEATHER_SETTINGS -> pageStateHolder.SaveableStateProvider(MainPage.WEATHER_SETTINGS) {
                    BackHandler { mainPage = MainPage.SETTINGS }
                    WeatherSettingsRoute(
                        onBack = { mainPage = MainPage.SETTINGS }
                    )
                }
                MainPage.SERVER_SETTINGS -> pageStateHolder.SaveableStateProvider(MainPage.SERVER_SETTINGS) {
                    BackHandler { mainPage = MainPage.SETTINGS }
                    ServerSettingsRoute(
                        onBack = { mainPage = MainPage.SETTINGS }
                    )
                }
            }

            AnimatedVisibility(
                visible = showBottomNav,
                enter = slideInVertically(initialOffsetY = { it }, animationSpec = tween(240)) +
                    fadeIn(animationSpec = tween(200)),
                exit = slideOutVertically(targetOffsetY = { it }, animationSpec = tween(180)) +
                    fadeOut(animationSpec = tween(140)),
                modifier = Modifier.align(Alignment.BottomCenter)
            ) {
                BottomFloatingGlassNav(
                    currentPage = mainPage,
                    isDark = isDarkMode,
                    onSelectPage = { target ->
                        if (target == MainPage.NOTIFICATION_CENTER && mainPage != MainPage.NOTIFICATION_CENTER) {
                            notificationBackTarget = MainPage.CHAT
                        }
                        mainPage = target
                    }
                )
            }
        }
    }
    NotificationGuideDialog()
}

@Composable
private fun BottomFloatingGlassNav(
    currentPage: String,
    isDark: Boolean,
    onSelectPage: (String) -> Unit
) {
    val selectedIndex = PrimaryNavPages.indexOf(currentPage).coerceAtLeast(0)
    val capsuleShape = RoundedCornerShape(29.dp)
    val gliderShape = RoundedCornerShape(24.dp)

    GlassSurface(
        shape = capsuleShape,
        elevated = true,
        modifier = Modifier
            .navigationBarsPadding()
            .padding(start = 20.dp, end = 20.dp, bottom = 10.dp)
            .fillMaxWidth()
            .height(58.dp)
    ) {
        BoxWithConstraints(
            modifier = Modifier
                .fillMaxSize()
                .padding(5.dp)
        ) {
            val tabWidth = maxWidth / PrimaryNavPages.size
            val gliderOffset by animateDpAsState(
                targetValue = tabWidth * selectedIndex,
                animationSpec = spring(
                    dampingRatio = 0.82f,
                    stiffness = Spring.StiffnessMediumLow
                ),
                label = "navGliderOffset"
            )

            Box(
                modifier = Modifier
                    .offset(x = gliderOffset)
                    .width(tabWidth)
                    .fillMaxHeight()
                    .clip(gliderShape)
                    .background(
                        Brush.linearGradient(
                            colors = if (isDark) {
                                listOf(
                                    Color(0xFFA99EF0).copy(alpha = 0.28f),
                                    Color(0xFF7258C2).copy(alpha = 0.20f)
                                )
                            } else {
                                listOf(
                                    Color(0xFF7C5CB0).copy(alpha = 0.22f),
                                    Color(0xFFA47EE8).copy(alpha = 0.14f)
                                )
                            }
                        )
                    )
                    .border(
                        width = 1.dp,
                        color = if (isDark) Color(0xFFA99EF0).copy(alpha = 0.40f)
                        else Color(0xFF7C5CB0).copy(alpha = 0.30f),
                        shape = gliderShape
                    )
            )

            Row(modifier = Modifier.fillMaxSize()) {
                PrimaryNavPages.forEach { page ->
                    val selected = page == currentPage
                    val label = when (page) {
                        MainPage.CHAT -> "聊天"
                        MainPage.PROFILE -> "陪伴"
                        MainPage.NOTIFICATION_CENTER -> "通知"
                        else -> "设置"
                    }
                    val tint = if (selected) {
                        MaterialTheme.colorScheme.primary
                    } else {
                        MaterialTheme.colorScheme.onSurfaceVariant
                    }
                    val interactionSource = remember { MutableInteractionSource() }

                    Column(
                        modifier = Modifier
                            .weight(1f)
                            .fillMaxHeight()
                            .clip(gliderShape)
                            .clickable(
                                interactionSource = interactionSource,
                                indication = null,
                                onClick = { onSelectPage(page) }
                            ),
                        horizontalAlignment = Alignment.CenterHorizontally,
                        verticalArrangement = Arrangement.Center
                    ) {
                        when (page) {
                            MainPage.CHAT -> ChatNavBubbleIcon(
                                tint = tint,
                                filled = selected,
                                modifier = Modifier.size(20.dp)
                            )
                            MainPage.PROFILE -> Icon(
                                imageVector = if (selected) Icons.Filled.Star else Icons.Outlined.Star,
                                contentDescription = label,
                                tint = tint,
                                modifier = Modifier.size(20.dp)
                            )
                            MainPage.NOTIFICATION_CENTER -> Icon(
                                imageVector = if (selected) Icons.Filled.Notifications else Icons.Outlined.Notifications,
                                contentDescription = label,
                                tint = tint,
                                modifier = Modifier.size(20.dp)
                            )
                            else -> Icon(
                                imageVector = if (selected) Icons.Filled.Settings else Icons.Outlined.Settings,
                                contentDescription = label,
                                tint = tint,
                                modifier = Modifier.size(20.dp)
                            )
                        }
                        Text(
                            text = label,
                            color = tint,
                            fontSize = 11.sp,
                            fontWeight = if (selected) FontWeight.Bold else FontWeight.Medium,
                            maxLines = 1
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun ChatNavBubbleIcon(
    tint: Color,
    filled: Boolean,
    modifier: Modifier = Modifier
) {
    Canvas(modifier = modifier) {
        val sx = size.width / 24f
        val sy = size.height / 24f
        val bubble = Path().apply {
            moveTo(12f * sx, 3.2f * sy)
            cubicTo(17.2f * sx, 3.2f * sy, 21f * sx, 6.6f * sy, 21f * sx, 11.2f * sy)
            cubicTo(21f * sx, 15.8f * sy, 17.2f * sx, 19.2f * sy, 12f * sx, 19.2f * sy)
            cubicTo(10.3f * sx, 19.2f * sy, 8.7f * sx, 18.8f * sy, 7.3f * sx, 18.1f * sy)
            lineTo(3.4f * sx, 20.4f * sy)
            lineTo(4.6f * sx, 16.3f * sy)
            cubicTo(3.6f * sx, 14.9f * sy, 3f * sx, 13.1f * sy, 3f * sx, 11.2f * sy)
            cubicTo(3f * sx, 6.6f * sy, 6.8f * sx, 3.2f * sy, 12f * sx, 3.2f * sy)
            close()
        }
        if (filled) {
            drawPath(path = bubble, color = tint.copy(alpha = 0.22f), style = Fill)
        }
        drawPath(
            path = bubble,
            color = tint,
            style = Stroke(
                width = 2.0f * minOf(sx, sy),
                cap = StrokeCap.Round,
                join = StrokeJoin.Round
            )
        )
        drawCircle(color = tint, radius = 1.15f * minOf(sx, sy), center = Offset(9f * sx, 11.2f * sy))
        drawCircle(color = tint, radius = 1.15f * minOf(sx, sy), center = Offset(12.5f * sx, 11.2f * sy))
        drawCircle(color = tint, radius = 1.15f * minOf(sx, sy), center = Offset(16f * sx, 11.2f * sy))
    }
}

private object MainPage {
    const val CHAT = "chat"
    const val SETTINGS = "settings"
    const val WEATHER_SETTINGS = "weather_settings"
    const val SERVER_SETTINGS = "server_settings"
    const val PROFILE = "profile"
    const val POINTS_HISTORY = "points_history"
    const val MAKEUP_CARD = "makeup_card"
    const val NOTIFICATION_CENTER = "notification_center"
}

@Composable
private fun NotificationGuideDialog() {
    val context = LocalContext.current
    val prefs = remember {
        context.getSharedPreferences("notification_guide", Context.MODE_PRIVATE)
    }
    val hasGuided = remember { prefs.getBoolean("has_guided", false) }

    if (hasGuided) return

    var showDialog by remember { mutableStateOf(true) }
    if (!showDialog) return

    TakiGlassDialog(
        onDismissRequest = { },
        title = "开启通知权限",
        actions = {
            PillButton("稍后") {
                prefs.edit().putBoolean("has_guided", true).apply()
                showDialog = false
            }
            PillButton("去设置", primary = true) {
                prefs.edit().putBoolean("has_guided", true).apply()
                showDialog = false
                val intent = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS).apply {
                    putExtra(Settings.EXTRA_APP_PACKAGE, context.packageName)
                }
                context.startActivity(intent)
            }
        }
    ) {
        Text(
            text = "你可以在系统设置中允许消息通知。关闭通知权限也不会删除聊天消息；下次打开应用仍可同步收件箱。后台提醒是否送达取决于设备和系统设置。",
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurface
        )
    }
}

@Preview(showBackground = true)
@Composable
private fun PreviewAppRoot() {
    MaterialTheme {
        AppRoot(
            isDarkMode = false,
            onToggleTheme = {}
        )
    }
}
