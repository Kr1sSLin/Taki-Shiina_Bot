package com.krisslin.androidaiassistant.feature.profile

import androidx.activity.compose.BackHandler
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
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Refresh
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
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.hilt.navigation.compose.hiltViewModel
import com.krisslin.androidaiassistant.core.ui.GlassSurface
import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiGlassDialog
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
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = Color.Transparent,
                    scrolledContainerColor = Color.Transparent
                ),
                title = { Text(if (showHistory) "补签卡记录" else "补签卡", fontWeight = FontWeight.Bold) },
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
                        Spacer(modifier = Modifier.height(10.dp))
                        PillButton(text = "重试", onClick = viewModel::refresh)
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
        TakiGlassDialog(
            onDismissRequest = { pendingDate = null },
            title = "使用补签卡",
            actions = {
                PillButton("取消") { pendingDate = null }
                PillButton("确认补签", primary = true) {
                    pendingDate = null
                    viewModel.useCard(confirmTarget)
                }
            }
        ) {
            Text(
                text = "确认为 $confirmTarget 补签吗？将消耗 1 张补签卡（当前可用 ${state.available} 张）。",
                style = MaterialTheme.typography.bodyMedium,
                color = MaterialTheme.colorScheme.onSurface
            )
        }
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
        contentPadding = PaddingValues(horizontal = 20.dp, vertical = 14.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp)
    ) {
        state.error?.let { error ->
            item(key = "error") {
                GlassSurface(shape = RoundedCornerShape(18.dp), modifier = Modifier.fillMaxWidth()) {
                    Row(
                        Modifier.fillMaxWidth().padding(horizontal = 14.dp, vertical = 8.dp),
                        verticalAlignment = Alignment.CenterVertically
                    ) {
                        Text(error, modifier = Modifier.weight(1f), color = MaterialTheme.colorScheme.error)
                        PillButton(text = "重试", onClick = onRetry)
                    }
                }
            }
        }
        item(key = "summary") {
            GlassSurface(shape = RoundedCornerShape(24.dp), modifier = Modifier.fillMaxWidth()) {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text(
                        "可用 ${state.available}/${state.maxAvailable} 张",
                        style = MaterialTheme.typography.titleMedium,
                        fontWeight = FontWeight.Bold
                    )
                    Text(
                        "每月 1 日发放 1 张，未使用可跨月结转，最多累积 12 张；需手动使用，可为任意历史缺口日期补签",
                        style = MaterialTheme.typography.bodySmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                    Text(
                        "累计获得 ${state.totalGranted} 张 · 已使用 ${state.used} 张",
                        style = MaterialTheme.typography.labelSmall,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
                }
            }
        }
        item(key = "calendar") {
            GlassSurface(shape = RoundedCornerShape(24.dp), modifier = Modifier.fillMaxWidth()) {
                Column(Modifier.fillMaxWidth().padding(20.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                    Text("可补签日期", style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.Bold)
                    Row(
                        Modifier.fillMaxWidth(),
                        verticalAlignment = Alignment.CenterVertically,
                        horizontalArrangement = Arrangement.SpaceBetween
                    ) {
                        Text("${month.year}年${month.monthValue}月", style = MaterialTheme.typography.titleSmall, fontWeight = FontWeight.SemiBold)
                        Row {
                            TextButton(onClick = { month = month.minusMonths(1) }) { Text("‹", fontSize = 18.sp) }
                            TextButton(onClick = { month = month.plusMonths(1) }) { Text("›", fontSize = 18.sp) }
                        }
                    }
                    Row(Modifier.fillMaxWidth()) {
                        listOf("一", "二", "三", "四", "五", "六", "日").forEach { day ->
                            Box(Modifier.weight(1f).height(32.dp), contentAlignment = Alignment.Center) {
                                Text(day, style = MaterialTheme.typography.labelMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
                            }
                        }
                    }
                    val first = month.atDay(1).dayOfWeek.value - 1
                    val weeks = (first + month.lengthOfMonth() + 6) / 7
                    repeat(weeks) { week ->
                        Row(Modifier.fillMaxWidth()) {
                            repeat(7) { column ->
                                val day = week * 7 + column - first + 1
                                Box(Modifier.weight(1f).height(38.dp), contentAlignment = Alignment.Center) {
                                    if (day in 1..month.lengthOfMonth()) {
                                        val date = month.atDay(day).toString()
                                        val canChoose = date in candidates && state.available > 0 && !state.using
                                        val isSelected = selected == date
                                        val cellShape = RoundedCornerShape(10.dp)
                                        Box(
                                            Modifier
                                                .size(40.dp, 32.dp)
                                                .clip(cellShape)
                                                .background(
                                                    when {
                                                        isSelected -> MaterialTheme.colorScheme.primary
                                                        canChoose -> MaterialTheme.colorScheme.primary.copy(alpha = 0.14f)
                                                        else -> Color.Transparent
                                                    }
                                                )
                                                .then(
                                                    if (canChoose && !isSelected) {
                                                        Modifier.border(1.dp, MaterialTheme.colorScheme.primary.copy(alpha = 0.48f), cellShape)
                                                    } else {
                                                        Modifier
                                                    }
                                                )
                                                .clickable(enabled = canChoose) { selected = date },
                                            contentAlignment = Alignment.Center
                                        ) {
                                            Text(
                                                day.toString(),
                                                color = when {
                                                    isSelected -> MaterialTheme.colorScheme.onPrimary
                                                    canChoose -> MaterialTheme.colorScheme.primary
                                                    else -> MaterialTheme.colorScheme.onSurfaceVariant
                                                },
                                                fontWeight = if (canChoose || isSelected) FontWeight.Bold else FontWeight.Normal,
                                                style = MaterialTheme.typography.bodyMedium
                                            )
                                        }
                                    }
                                }
                            }
                        }
                    }
                    Spacer(Modifier.height(4.dp))
                    PillButton(
                        text = "补签",
                        enabled = selected in candidates && state.available > 0 && !state.using,
                        primary = true,
                        onClick = { selected?.let(onRequestUse) }
                    )
                }
            }
        }
        item(key = "history") {
            PillButton(text = "补签卡记录", onClick = onHistory)
        }
    }
}

@Composable
private fun MakeupCardHistoryContent(state: MakeupCardUiState) {
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(horizontal = 20.dp, vertical = 12.dp)) {
        item {
            GlassSurface(
                shape = RoundedCornerShape(24.dp),
                modifier = Modifier.fillMaxWidth()
            ) {
                Column(Modifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    if (state.history.isEmpty()) Text("还没有补签卡记录", style = MaterialTheme.typography.bodyMedium)
                    else state.history.forEach { HistoryRow(it) }
                    Text(
                        "累计获得 ${state.totalGranted} 张 · 已使用 ${state.used} 张",
                        style = MaterialTheme.typography.bodyMedium,
                        color = MaterialTheme.colorScheme.onSurfaceVariant
                    )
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
                fontWeight = FontWeight.Medium,
                color = MaterialTheme.colorScheme.onSurface
            )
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
            fontWeight = FontWeight.SemiBold,
            color = if (card.status == "USED") {
                MaterialTheme.colorScheme.onSurfaceVariant
            } else {
                MaterialTheme.colorScheme.primary
            }
        )
    }
}

private fun makeupStatusText(status: String, usedForDate: String?): String = when (status) {
    "USED" -> if (usedForDate.isNullOrBlank()) "已使用" else "已用于补签 $usedForDate"
    else -> status
}
