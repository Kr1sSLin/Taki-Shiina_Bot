package com.krisslin.androidaiassistant.feature.profile

import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiDialogShape
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.TopAppBarDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.draw.clip
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.hilt.navigation.compose.hiltViewModel
import com.krisslin.androidaiassistant.core.ui.GlassSurface

/**
 * 「我的陪伴」页（PRD FR-14 / FR-15 / FR-19）。
 *
 * 内容：熊猫成长等级卡片（含升级进度条）、积分余额（入口：积分流水）、
 * 补签卡（入口：补签）、等级说明表。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ProfileRoute(
    onBack: () -> Unit,
    onNavigateToHistory: () -> Unit,
    onNavigateToMakeupCard: () -> Unit,
    viewModel: ProfileViewModel = hiltViewModel()
) {
    val state by viewModel.state.collectAsState()

    // 首屏拉取一次（本期不做下拉刷新）；手动刷新见右上角按钮
    LaunchedEffect(Unit) {
        viewModel.refresh()
    }

    Scaffold(
        containerColor = Color.Transparent,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent, scrolledContainerColor = Color.Transparent),
                title = { Text("我的陪伴") },
                navigationIcon = {
                    IconButton(onClick = onBack) {
                        Icon(
                            imageVector = Icons.AutoMirrored.Filled.ArrowBack,
                            contentDescription = "返回"
                        )
                    }
                },
                actions = {
                    IconButton(onClick = viewModel::refresh) {
                        Icon(
                            imageVector = Icons.Filled.Refresh,
                            contentDescription = "刷新"
                        )
                    }
                }
            )
        }
    ) { padding ->
        Box(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
        ) {
            when {
                // 首次加载：避免用空数据闪一屏
                state.loading && state.continuousDays == 0 && state.levelTable.isEmpty() ->
                    CircularProgressIndicator(modifier = Modifier.align(Alignment.Center))

                // 无缓存可展示的失败态
                state.error != null && state.continuousDays == 0 && state.levelTable.isEmpty() ->
                    Column(
                        modifier = Modifier
                            .align(Alignment.Center)
                            .padding(24.dp),
                        horizontalAlignment = Alignment.CenterHorizontally
                    ) {
                        Text(
                            text = state.error.orEmpty(),
                            style = MaterialTheme.typography.bodyMedium,
                            color = MaterialTheme.colorScheme.error
                        )
                        Spacer(modifier = Modifier.height(8.dp))
                        TextButton(onClick = viewModel::refresh) {
                            Text("重试")
                        }
                    }

                else -> ProfileContent(
                    state = state,
                    onNavigateToHistory = onNavigateToHistory,
                    onNavigateToMakeupCard = onNavigateToMakeupCard,
                    onRetry = viewModel::refresh
                )
            }
        }
    }
}

@Composable
private fun ProfileContent(
    state: ProfileUiState,
    onNavigateToHistory: () -> Unit,
    onNavigateToMakeupCard: () -> Unit,
    onRetry: () -> Unit
) {
    var showLevels by remember { mutableStateOf(false) }
    val currentIndex = state.levelTable.indexOfFirst { it.levelCode == state.levelCode }
    val start = (currentIndex - 1).coerceIn(0, (state.levelTable.size - 3).coerceAtLeast(0))
    val milestones = state.levelTable.drop(start).take(3)
    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(horizontal = 20.dp, vertical = 16.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp)
    ) {
        state.error?.let { error -> item(key = "error") { ErrorBanner(error, onRetry) } }
        item(key = "level_card") { LevelCard(state) }
        item(key = "balances") {
            Row(horizontalArrangement = Arrangement.spacedBy(16.dp)) {
                SummaryCard("积分余额", state.balance.toString(), onNavigateToHistory, Modifier.weight(1f))
                SummaryCard("可用补签卡", "${state.availableMakeupCards} / ${state.makeupCardMax}", onNavigateToMakeupCard, Modifier.weight(1f))
            }
        }
        item(key = "milestones") {
            Card(shape = RoundedCornerShape(24.dp), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.96f))) {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
                    Text("成长里程碑", style = MaterialTheme.typography.titleSmall)
                    if (milestones.isEmpty()) Text("暂无等级配置", style = MaterialTheme.typography.bodyMedium)
                    milestones.forEach { item ->
                        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                            Text(item.levelName, modifier = Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp), color = if (item.levelCode == state.levelCode) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurface)
                            Text("${item.thresholdDays} 天 · ${if (item.levelCode == state.levelCode) "当前等级" else if (item.reached) "已达成" else "待解锁"}", style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
                        }
                    }
                    TextButton(onClick = { showLevels = true }) { Text("等级说明") }
                }
            }
        }
        item(key = "actions") {
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                TextButton(onClick = onNavigateToHistory, modifier = Modifier.background(MaterialTheme.colorScheme.primaryContainer, CircleShape)) { Text("积分流水") }
                TextButton(onClick = onNavigateToMakeupCard, modifier = Modifier.background(MaterialTheme.colorScheme.primaryContainer, CircleShape)) { Text("使用补签卡") }
            }
        }
    }
    if (showLevels) {
        AlertDialog(onDismissRequest = { showLevels = false }, title = { Text("等级说明") },
            shape = TakiDialogShape, containerColor = MaterialTheme.colorScheme.surface,
            text = { Column { state.levelTable.forEach { LevelThresholdRow(it) } } },
            confirmButton = {
                Row(Modifier.fillMaxWidth()) { PillButton("关闭") { showLevels = false } }
            })
    }
}

@Composable
private fun SummaryCard(title: String, value: String, onClick: () -> Unit, modifier: Modifier = Modifier) {
    Card(modifier = modifier.clickable(onClick = onClick), shape = RoundedCornerShape(20.dp),
        colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.96f))) {
        Column(Modifier.fillMaxWidth().padding(16.dp)) {
            Text(title, style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Spacer(Modifier.height(6.dp))
            Text(value, style = MaterialTheme.typography.headlineSmall.copy(fontWeight = FontWeight.Bold), color = MaterialTheme.colorScheme.onSurface)
        }
    }
}

@Composable
private fun LevelCard(state: ProfileUiState) {
    val title = if (state.levelCode == "NONE" || state.levelName.isBlank()) "还没有等级称号" else state.levelName
    GlassSurface(RoundedCornerShape(24.dp), Modifier.fillMaxWidth()) {
        Column(Modifier.fillMaxWidth().padding(20.dp)) {
            Text("熊猫成长等级", style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Spacer(Modifier.height(8.dp))
            Text(title, style = MaterialTheme.typography.headlineMedium.copy(fontWeight = FontWeight.Bold), color = MaterialTheme.colorScheme.primary)
            Spacer(Modifier.height(8.dp))
            Text("已连续陪伴 ${state.continuousDays} 天", style = MaterialTheme.typography.bodyMedium)
            Spacer(Modifier.height(10.dp))
            LinearProgressIndicator(progress = { levelProgress(state) }, modifier = Modifier.fillMaxWidth().height(8.dp).clip(RoundedCornerShape(4.dp)),
                color = MaterialTheme.colorScheme.primary, trackColor = MaterialTheme.colorScheme.surfaceVariant)
            Spacer(Modifier.height(8.dp))
            Text(if (state.nextLevelName == null) "已是最高等级 传奇熊猫" else "距离${state.nextLevelName}，还差 ${state.daysToNextLevel ?: 0} 天",
                style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

/** 升级进度 =（当前连续天数 − 当前等级阈值）/（下一等级阈值 − 当前等级阈值）。 */
private fun levelProgress(state: ProfileUiState): Float {
    val nextThreshold = state.nextLevelThresholdDays ?: return 1f
    val currentThreshold = state.levelTable
        .firstOrNull { it.levelCode == state.levelCode }
        ?.thresholdDays
        ?: 0
    if (nextThreshold <= currentThreshold) return 0f
    val ratio = (state.continuousDays - currentThreshold).toFloat() /
        (nextThreshold - currentThreshold).toFloat()
    return ratio.coerceIn(0f, 1f)
}

@Composable
private fun LevelThresholdRow(item: LevelThresholdUi) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 8.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        // 设计稿等级表只有“名称 + 天数阈值”；已达成用强调色区分，不加文案
        val color = if (item.reached) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurface
        Text(text = item.levelName, style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp), color = color, modifier = Modifier.width(180.dp))
        Text(text = item.thresholdDays.toString(), style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp), color = color)
    }
}

@Composable
private fun ErrorBanner(
    message: String,
    onRetry: () -> Unit
) {
    Row(
        modifier = Modifier.fillMaxWidth(),
        verticalAlignment = Alignment.CenterVertically
    ) {
        Text(
            text = message,
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.error,
            modifier = Modifier.weight(1f)
        )
        TextButton(onClick = onRetry) {
            Text("重试")
        }
    }
}
