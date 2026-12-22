package com.krisslin.androidaiassistant.feature.profile

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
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
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Refresh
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
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.hilt.navigation.compose.hiltViewModel
import com.krisslin.androidaiassistant.core.ui.GlassSurface
import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiGlassDialog
import com.krisslin.androidaiassistant.core.ui.isTakiDarkTheme

/**
 * 「我的陪伴」页（PRD FR-14 / FR-15 / FR-19）。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun ProfileRoute(
    onBack: () -> Unit,
    onNavigateToHistory: () -> Unit,
    onNavigateToMakeupCard: () -> Unit,
    bottomNavPadding: Dp = 0.dp,
    viewModel: ProfileViewModel = hiltViewModel()
) {
    val state by viewModel.state.collectAsState()

    LaunchedEffect(Unit) {
        viewModel.refresh()
    }

    Scaffold(
        containerColor = Color.Transparent,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = Color.Transparent,
                    scrolledContainerColor = Color.Transparent
                ),
                title = { Text("我的陪伴", fontWeight = FontWeight.Bold) },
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
                state.loading && state.continuousDays == 0 && state.levelTable.isEmpty() ->
                    CircularProgressIndicator(modifier = Modifier.align(Alignment.Center))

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
                        Spacer(modifier = Modifier.height(10.dp))
                        PillButton(text = "重试", onClick = viewModel::refresh)
                    }

                else -> ProfileContent(
                    state = state,
                    bottomNavPadding = bottomNavPadding,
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
    bottomNavPadding: Dp,
    onNavigateToHistory: () -> Unit,
    onNavigateToMakeupCard: () -> Unit,
    onRetry: () -> Unit
) {
    var showLevels by remember { mutableStateOf(false) }
    val dark = isTakiDarkTheme()
    val currentIndex = state.levelTable.indexOfFirst { it.levelCode == state.levelCode }
    val start = (currentIndex - 1).coerceIn(0, (state.levelTable.size - 3).coerceAtLeast(0))
    val milestones = state.levelTable.drop(start).take(3)

    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(
            start = 20.dp,
            end = 20.dp,
            top = 12.dp,
            bottom = 18.dp + bottomNavPadding
        ),
        verticalArrangement = Arrangement.spacedBy(14.dp)
    ) {
        state.error?.let { error -> item(key = "error") { ErrorBanner(error, onRetry) } }
        item(key = "level_card") { LevelCard(state) }
        item(key = "balances") {
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                SummaryCard("积分余额", state.balance.toString(), "流水 ›", onNavigateToHistory, Modifier.weight(1f))
                SummaryCard("可用补签卡", "${state.availableMakeupCards} / ${state.makeupCardMax}", "补签 ›", onNavigateToMakeupCard, Modifier.weight(1f))
            }
        }
        item(key = "milestones") {
            GlassSurface(shape = RoundedCornerShape(24.dp), modifier = Modifier.fillMaxWidth()) {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Row(
                        modifier = Modifier.fillMaxWidth(),
                        horizontalArrangement = Arrangement.SpaceBetween,
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text("成长里程碑", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.Bold)
                        TextButton(onClick = { showLevels = true }) { Text("等级说明") }
                    }
                    if (milestones.isEmpty()) {
                        Text("暂无等级配置", style = MaterialTheme.typography.bodyMedium)
                    }
                    milestones.forEach { item ->
                        val isCurrent = item.levelCode == state.levelCode
                        val rowShape = RoundedCornerShape(14.dp)
                        Row(
                            modifier = Modifier
                                .fillMaxWidth()
                                .clip(rowShape)
                                .background(
                                    if (isCurrent) MaterialTheme.colorScheme.primary.copy(alpha = if (dark) 0.22f else 0.14f)
                                    else if (dark) Color.White.copy(alpha = 0.04f) else Color.White.copy(alpha = 0.36f)
                                )
                                .then(
                                    if (isCurrent) Modifier.border(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.45f), rowShape)
                                    else Modifier
                                )
                                .padding(horizontal = 12.dp, vertical = 10.dp),
                            verticalAlignment = Alignment.CenterVertically
                        ) {
                            Text(
                                item.levelName,
                                modifier = Modifier.weight(1f),
                                style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp),
                                fontWeight = if (isCurrent) FontWeight.Bold else FontWeight.Medium,
                                color = if (isCurrent) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurface
                            )
                            Text(
                                "${item.thresholdDays} 天 · ${if (isCurrent) "当前等级" else if (item.reached) "已达成" else "待解锁"}",
                                style = MaterialTheme.typography.labelMedium,
                                color = MaterialTheme.colorScheme.onSurfaceVariant
                            )
                        }
                    }
                }
            }
        }
        item(key = "actions") {
            Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
                PillButton(text = "积分流水", onClick = onNavigateToHistory)
                PillButton(text = "使用补签卡", onClick = onNavigateToMakeupCard)
            }
        }
    }

    if (showLevels) {
        TakiGlassDialog(
            onDismissRequest = { showLevels = false },
            title = "等级说明",
            actions = {
                PillButton(text = "关闭", primary = true) { showLevels = false }
            }
        ) {
            Column {
                state.levelTable.forEach { LevelThresholdRow(it) }
            }
        }
    }
}

@Composable
private fun SummaryCard(
    title: String,
    value: String,
    actionHint: String,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    GlassSurface(
        shape = RoundedCornerShape(22.dp),
        modifier = modifier.clickable(onClick = onClick)
    ) {
        Column(Modifier.fillMaxWidth().padding(16.dp)) {
            Text(
                title,
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            Spacer(Modifier.height(8.dp))
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.Bottom
            ) {
                Text(
                    value,
                    style = MaterialTheme.typography.headlineSmall.copy(fontWeight = FontWeight.ExtraBold),
                    color = MaterialTheme.colorScheme.onSurface
                )
                Text(
                    actionHint,
                    style = MaterialTheme.typography.labelMedium,
                    fontWeight = FontWeight.Bold,
                    color = MaterialTheme.colorScheme.primary
                )
            }
        }
    }
}

@Composable
private fun LevelCard(state: ProfileUiState) {
    val title = if (state.levelCode == "NONE" || state.levelName.isBlank()) "还没有等级称号" else state.levelName
    GlassSurface(
        shape = RoundedCornerShape(24.dp),
        elevated = true,
        modifier = Modifier.fillMaxWidth()
    ) {
        Column(Modifier.fillMaxWidth().padding(20.dp)) {
            Text(
                "熊猫成长等级",
                style = MaterialTheme.typography.labelMedium,
                fontWeight = FontWeight.SemiBold,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
            Spacer(Modifier.height(6.dp))
            Text(
                title,
                style = MaterialTheme.typography.headlineMedium.copy(fontWeight = FontWeight.ExtraBold),
                color = MaterialTheme.colorScheme.primary
            )
            Spacer(Modifier.height(6.dp))
            Text(
                "已连续陪伴 ${state.continuousDays} 天",
                style = MaterialTheme.typography.bodyMedium,
                fontWeight = FontWeight.Medium
            )
            Spacer(Modifier.height(12.dp))
            LinearProgressIndicator(
                progress = { levelProgress(state) },
                modifier = Modifier
                    .fillMaxWidth()
                    .height(9.dp)
                    .clip(RoundedCornerShape(5.dp)),
                color = MaterialTheme.colorScheme.primary,
                trackColor = MaterialTheme.colorScheme.primary.copy(alpha = 0.16f)
            )
            Spacer(Modifier.height(8.dp))
            Text(
                if (state.nextLevelName == null) "已是最高等级 传奇熊猫"
                else "距离${state.nextLevelName}，还差 ${state.daysToNextLevel ?: 0} 天",
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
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
            .padding(vertical = 7.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        val color = if (item.reached) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurface
        Text(
            text = item.levelName,
            style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp),
            fontWeight = if (item.reached) FontWeight.SemiBold else FontWeight.Normal,
            color = color,
            modifier = Modifier.width(180.dp)
        )
        Text(
            text = "${item.thresholdDays} 天",
            style = MaterialTheme.typography.bodyMedium.copy(fontSize = 14.sp),
            color = color
        )
    }
}

@Composable
private fun ErrorBanner(
    message: String,
    onRetry: () -> Unit
) {
    GlassSurface(shape = RoundedCornerShape(18.dp), modifier = Modifier.fillMaxWidth()) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .padding(horizontal = 14.dp, vertical = 8.dp),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text(
                text = message,
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.error,
                modifier = Modifier.weight(1f)
            )
            PillButton(text = "重试", onClick = onRetry)
        }
    }
}
