package com.krisslin.androidaiassistant.feature.profile

import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiDialogShape
import androidx.activity.compose.BackHandler
import androidx.compose.foundation.background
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
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.ui.unit.sp
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.shape.CircleShape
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
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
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
import androidx.compose.ui.unit.dp
import androidx.hilt.navigation.compose.hiltViewModel
import java.time.YearMonth

/**
 * 补签卡页（PRD FR-19 ~ FR-22）。
 *
 * 补签**必须由用户点击 + 二次确认**才会调用接口（FR-20），系统不做任何自动使用。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MakeupCardRoute(
    onBack: () -> Unit,
    viewModel: MakeupCardViewModel = hiltViewModel()
) {
    val state by viewModel.state.collectAsState()
    val snackbarHostState = remember { SnackbarHostState() }
    // 待确认的补签日期：非空时弹出二次确认
    var pendingDate by remember { mutableStateOf<String?>(null) }
    var showHistory by remember { mutableStateOf(false) }
    BackHandler(enabled = showHistory) { showHistory = false }

    val message = state.message
    LaunchedEffect(message) {
        if (!message.isNullOrBlank()) {
            snackbarHostState.showSnackbar(message)
            viewModel.consumeMessage()
        }
    }

    Scaffold(
        containerColor = Color.Transparent,
        topBar = {
            TopAppBar(
                colors = TopAppBarDefaults.topAppBarColors(containerColor = Color.Transparent, scrolledContainerColor = Color.Transparent),
                title = { Text(if (showHistory) "补签卡记录" else "补签卡") },
                navigationIcon = {
                    IconButton(onClick = { if (showHistory) showHistory = false else onBack() }) {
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
        },
        snackbarHost = { SnackbarHost(hostState = snackbarHostState) }
    ) { padding ->
        Box(
            modifier = Modifier
                .fillMaxSize()
                .padding(padding)
        ) {
            when {
                state.loading && state.candidates.isEmpty() && state.history.isEmpty() ->
                    CircularProgressIndicator(modifier = Modifier.align(Alignment.Center))

                state.error != null && state.candidates.isEmpty() && state.history.isEmpty() ->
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

                showHistory -> MakeupCardHistoryContent(state)
                else -> MakeupCardContent(
                    state = state,
                    onRequestUse = { date -> pendingDate = date },
                    onHistory = { showHistory = true },
                    onRetry = viewModel::refresh
                )
            }
        }
    }

    val confirmTarget = pendingDate
    if (confirmTarget != null) {
        AlertDialog(
            onDismissRequest = { pendingDate = null },
            title = { Text("使用补签卡") },
            text = {
                Text("确认为 $confirmTarget 补签吗？将消耗 1 张补签卡（当前可用 ${state.available} 张）。")
            },
            shape = TakiDialogShape,
            containerColor = MaterialTheme.colorScheme.surface,
            confirmButton = {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    PillButton("取消") { pendingDate = null }
                    PillButton("确认补签") {
                        pendingDate = null
                        // FR-20：仅在此用户确认回调里发起补签请求
                        viewModel.useCard(confirmTarget)
                    }
                }
            }
        )
    }
}

@Composable
private fun MakeupCardContent(
    state: MakeupCardUiState,
    onRequestUse: (String) -> Unit,
    onHistory: () -> Unit,
    onRetry: () -> Unit
) {
    var month by remember { mutableStateOf(YearMonth.now()) }
    var selected by remember { mutableStateOf<String?>(null) }
    val candidates = state.candidates.map { it.date }.toSet()
    LazyColumn(
        modifier = Modifier.fillMaxSize(),
        contentPadding = PaddingValues(horizontal = 20.dp, vertical = 16.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp)
    ) {
        state.error?.let { error -> item(key = "error") {
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                Text(error, modifier = Modifier.weight(1f), color = MaterialTheme.colorScheme.error)
                TextButton(onClick = onRetry) { Text("重试") }
            }
        } }
        item(key = "summary") {
            Card(shape = RoundedCornerShape(20.dp), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.96f))) {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text("可用 ${state.available}/${state.maxAvailable} 张", style = MaterialTheme.typography.bodyLarge)
                    Text("每月 1 日发放 1 张，未使用可跨月结转，最多累积 12 张；需手动使用，可为任意历史缺口日期补签", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                    Text("累计获得 ${state.totalGranted} 张 · 已使用 ${state.used} 张", style = MaterialTheme.typography.labelSmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
            }
        }
        item(key = "calendar") {
            Card(shape = RoundedCornerShape(20.dp), colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.96f))) {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("可补签日期", style = MaterialTheme.typography.titleMedium)
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.SpaceBetween) {
                        Text("${month.year}年${month.monthValue}月", style = MaterialTheme.typography.titleSmall)
                        Row {
                            TextButton(onClick = { month = month.minusMonths(1) }) { Text("‹") }
                            TextButton(onClick = { month = month.plusMonths(1) }) { Text("›") }
                        }
                    }
                    Row(Modifier.fillMaxWidth()) { listOf("一", "二", "三", "四", "五", "六", "日").forEach { day ->
                        Box(Modifier.weight(1f).height(32.dp), contentAlignment = Alignment.Center) { Text(day, style = MaterialTheme.typography.labelMedium) }
                    } }
                    val first = month.atDay(1).dayOfWeek.value - 1
                    val weeks = (first + month.lengthOfMonth() + 6) / 7
                    repeat(weeks) { week ->
                        Row(Modifier.fillMaxWidth()) {
                            repeat(7) { column ->
                                val day = week * 7 + column - first + 1
                                // 设计稿：日期行距 44，选中为 40×30 小圆角块
                                Box(Modifier.weight(1f).height(34.dp), contentAlignment = Alignment.Center) {
                                    if (day in 1..month.lengthOfMonth()) {
                                        val date = month.atDay(day).toString()
                                        val canChoose = date in candidates && state.available > 0 && !state.using
                                        Box(Modifier.size(40.dp, 30.dp).background(if (selected == date) MaterialTheme.colorScheme.primaryContainer else Color.Transparent, RoundedCornerShape(4.dp))
                                            .clickable(enabled = canChoose) { selected = date }, contentAlignment = Alignment.Center) {
                                            Text(day.toString(), color = if (canChoose) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.onSurfaceVariant,
                                                style = MaterialTheme.typography.bodyMedium)
                                        }
                                    }
                                }
                            }
                        }
                    }
                    TextButton(onClick = { selected?.let(onRequestUse) }, enabled = selected in candidates && state.available > 0 && !state.using,
                        modifier = Modifier.background(MaterialTheme.colorScheme.primaryContainer, CircleShape)) { Text("补签") }
                }
            }
        }
        item(key = "history") { TextButton(onClick = onHistory) { Text("补签卡记录") } }
    }
}

@Composable
private fun MakeupCardHistoryContent(state: MakeupCardUiState) {
    // 设计稿：记录与累计汇总同在一张圆角 24 卡片内
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(horizontal = 20.dp, vertical = 12.dp)) {
        item {
            Card(
                modifier = Modifier.fillMaxWidth(),
                shape = RoundedCornerShape(24.dp),
                colors = CardDefaults.cardColors(containerColor = MaterialTheme.colorScheme.surface.copy(alpha = 0.96f))
            ) {
                Column(Modifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    if (state.history.isEmpty()) Text("还没有补签卡记录", style = MaterialTheme.typography.bodyMedium)
                    else state.history.forEach { HistoryRow(it) }
                    Text("累计获得 ${state.totalGranted} 张 · 已使用 ${state.used} 张", style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
            }
        }
    }
}

@Composable
private fun HistoryRow(card: MakeupCardHistoryItemUi) {
    Row(
            modifier = Modifier.fillMaxWidth(),
            verticalAlignment = Alignment.CenterVertically
        ) {
            Column(modifier = Modifier.weight(1f)) {
                Text(
                    text = "${card.grantedMonth} 发放",
                    style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp),
                    color = MaterialTheme.colorScheme.onSurface
                )
                // 设计稿未出现“可用”的副说明；已使用时保留补签日期
                if (card.status == "USED") {
                    Spacer(modifier = Modifier.height(2.dp))
                    Text(
                        text = makeupStatusText(card.status, card.usedForDate),
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
            Text(
                text = if (card.status == "USED") "已使用" else "可用",
                style = MaterialTheme.typography.labelMedium,
                color = if (card.status == "USED") {
                    MaterialTheme.colorScheme.onSurfaceVariant
                } else {
                    MaterialTheme.colorScheme.primary
                }
            )
        }
}

/** 补签卡状态文案（契约 2.8 / 5.4：AVAILABLE / USED）。 */
private fun makeupStatusText(status: String, usedForDate: String?): String = when (status) {
    "USED" -> if (usedForDate.isNullOrBlank()) "已使用" else "已用于补签 $usedForDate"
    else -> status
}
