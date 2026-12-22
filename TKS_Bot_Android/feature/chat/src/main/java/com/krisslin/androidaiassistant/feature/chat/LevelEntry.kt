package com.krisslin.androidaiassistant.feature.chat

import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import com.krisslin.androidaiassistant.core.ui.GlassSurface
import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.TakiGlassDialog

@Composable
fun LevelEntryChip(
    levelName: String,
    continuousDays: Int,
    balance: Int,
    onClick: () -> Unit,
    modifier: Modifier = Modifier
) {
    val shape = RoundedCornerShape(21.dp)
    val badgeShape = RoundedCornerShape(12.dp)
    GlassSurface(shape = shape, modifier = modifier.height(42.dp).clickable(onClick = onClick)) {
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .align(Alignment.Center)
                .padding(horizontal = 12.dp),
            verticalAlignment = Alignment.CenterVertically,
            horizontalArrangement = Arrangement.SpaceBetween
        ) {
            Row(
                modifier = Modifier.weight(1f),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Box(
                    modifier = Modifier
                        .clip(badgeShape)
                        .background(
                            Brush.linearGradient(
                                colors = listOf(
                                    Color(0xFFF7D774).copy(alpha = 0.34f),
                                    Color(0xFFD8A32B).copy(alpha = 0.22f)
                                )
                            )
                        )
                        .border(1.dp, Color(0xFFD8A32B).copy(alpha = 0.44f), badgeShape)
                        .padding(horizontal = 9.dp, vertical = 3.dp)
                ) {
                    Text(
                        text = levelName.ifBlank { "还没有等级称号" },
                        style = MaterialTheme.typography.labelMedium,
                        fontWeight = FontWeight.Bold,
                        color = MaterialTheme.colorScheme.onSurface,
                        maxLines = 1,
                        overflow = TextOverflow.Ellipsis
                    )
                }
            }
            Spacer(modifier = Modifier.width(8.dp))
            Text(
                text = "陪伴 $continuousDays 天 · $balance 积分 ›",
                style = MaterialTheme.typography.labelMedium,
                fontWeight = FontWeight.SemiBold,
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

    TakiGlassDialog(
        onDismissRequest = onDismiss,
        title = title,
        actions = {
            PillButton(
                text = if (isRestore) "太好了" else "继续陪他",
                primary = true,
                onClick = onDismiss
            )
        }
    ) {
        Text(
            text = body,
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurface
        )
    }
}
