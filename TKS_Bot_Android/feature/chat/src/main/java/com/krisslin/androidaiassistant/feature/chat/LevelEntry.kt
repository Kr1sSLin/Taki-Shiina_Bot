package com.krisslin.androidaiassistant.feature.chat

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.clickable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.krisslin.androidaiassistant.core.ui.GlassSurface

@Composable
fun LevelEntryChip(
    levelName: String,
    continuousDays: Int,
    balance: Int,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    val shape = RoundedCornerShape(16.dp)
    GlassSurface(shape, modifier.height(40.dp).clickable(onClick = onClick)) {
        Row(
            modifier = Modifier.fillMaxWidth().align(Alignment.Center).padding(horizontal = 12.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Text(
                text = levelName.ifBlank { "还没有等级称号" },
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.primary,
                maxLines = 1,
                overflow = TextOverflow.Ellipsis,
                modifier = Modifier.weight(1f)
            )
            Text(
                text = "陪伴 $continuousDays 天  ·  $balance 积分",
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                maxLines = 1
            )
        }
    }
}

/**
 * 升级 / 等级恢复庆祝弹窗（PRD FR-16 升级庆祝；EDGE-11 区分“首次达成”与“补签恢复”文案）。
 */
@Composable
fun LevelCelebrationDialog(
    celebration: LevelCelebrationUi,
    onDismiss: () -> Unit
) {
    val isRestore = celebration.changeType == "RESTORE"
    val title = if (isRestore) "等级已恢复" else "🎉 升级啦！"
    val body = buildString {
        if (isRestore) {
            append("补上去的那天没白费，称号「${celebration.levelName}」回来了。\n")
        } else {
            append("陪立希的第 ${celebration.continuousDays} 天，解锁新称号「${celebration.levelName}」。\n")
        }
        append("当前连续陪伴 ${celebration.continuousDays} 天。")
        val nextName = celebration.nextLevelName
        val remaining = celebration.daysToNextLevel
        if (nextName != null && remaining != null) {
            append("\n距「$nextName」还差 $remaining 天。")
        } else if (nextName == null) {
            append("\n已经是最高等级「传奇熊猫」了。")
        }
    }

    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(text = title, fontWeight = FontWeight.Bold) },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Text(text = body)
            }
        },
        confirmButton = {
            TextButton(onClick = onDismiss) {
                Text(text = if (isRestore) "太好了" else "继续陪他", color = Color.Unspecified)
            }
        }
    )
}
