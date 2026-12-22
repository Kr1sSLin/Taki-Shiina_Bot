package com.krisslin.androidaiassistant.feature.interaction

import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.rememberModalBottomSheetState
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.krisslin.androidaiassistant.core.ui.ElevatedGlassSurface
import com.krisslin.androidaiassistant.core.ui.PillButton
import com.krisslin.androidaiassistant.core.ui.isTakiDarkTheme

private const val DISABLED_ALPHA = 0.44f
private const val FALLBACK_ICON = "🎁"

/**
 * 互动菜单底部液态玻璃面板（PRD FR-1 / FR-4 / FR-5 / US-1）。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun InteractionMenuSheet(
    state: InteractionMenuUiState,
    onItemSelected: (InteractionMenuItemUi) -> Unit,
    onDismiss: () -> Unit,
    onRetry: () -> Unit
) {
    val sheetState = rememberModalBottomSheetState(skipPartiallyExpanded = true)

    ModalBottomSheet(
        onDismissRequest = onDismiss,
        sheetState = sheetState,
        containerColor = Color.Transparent,
        scrimColor = Color.Black.copy(alpha = 0.35f),
        dragHandle = null
    ) {
        ElevatedGlassSurface(
            shape = RoundedCornerShape(26.dp),
            modifier = Modifier
                .fillMaxWidth()
                .padding(start = 16.dp, end = 16.dp, bottom = 20.dp)
        ) {
            Column(
                modifier = Modifier
                    .fillMaxWidth()
                    .padding(vertical = 18.dp)
            ) {
                Column(
                    modifier = Modifier
                        .fillMaxWidth()
                        .padding(horizontal = 20.dp)
                ) {
                    Text(
                        text = "送点什么给立希？",
                        style = MaterialTheme.typography.titleLarge,
                        fontWeight = FontWeight.Bold,
                        color = MaterialTheme.colorScheme.onSurface
                    )
                    Spacer(modifier = Modifier.height(6.dp))
                    Text(
                        text = "积分余额 ${state.balance}",
                        style = MaterialTheme.typography.bodyMedium,
                        fontWeight = FontWeight.SemiBold,
                        color = MaterialTheme.colorScheme.primary
                    )
                }
                Spacer(modifier = Modifier.height(10.dp))

                when {
                    state.error != null -> InteractionErrorBlock(
                        message = state.error.orEmpty(),
                        onRetry = onRetry
                    )

                    state.loading && state.items.isEmpty() -> InteractionLoadingBlock()

                    state.items.isEmpty() -> InteractionEmptyBlock()

                    else -> LazyColumn(modifier = Modifier.fillMaxWidth()) {
                        items(state.items, key = { it.id }) { item ->
                            InteractionItemRow(
                                item = item,
                                onClick = { onItemSelected(item) }
                            )
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun InteractionItemRow(
    item: InteractionMenuItemUi,
    onClick: () -> Unit
) {
    val dark = isTakiDarkTheme()
    val iconShape = RoundedCornerShape(13.dp)
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .alpha(if (item.affordable) 1f else DISABLED_ALPHA)
            .clickable(enabled = item.affordable, onClick = onClick)
            .padding(horizontal = 20.dp, vertical = 7.dp),
        verticalAlignment = Alignment.CenterVertically
    ) {
        val icon = when (item.id) {
            "coffee" -> R.drawable.gift_coffee
            "noodles" -> R.drawable.gift_noodles
            "gamepad" -> R.drawable.gift_controller
            "white_dragon" -> R.drawable.gift_cigarette
            "energy_bar" -> R.drawable.gift_chocolate
            else -> null
        }
        Box(
            modifier = Modifier
                .size(42.dp)
                .clip(iconShape)
                .background(if (dark) Color.White.copy(alpha = 0.08f) else Color.White.copy(alpha = 0.52f))
                .border(1.dp, Color.White.copy(alpha = if (dark) 0.16f else 0.72f), iconShape),
            contentAlignment = Alignment.Center
        ) {
            if (icon != null) {
                Image(painterResource(icon), contentDescription = null, modifier = Modifier.size(30.dp))
            } else {
                Text(text = item.icon.ifBlank { FALLBACK_ICON }, fontSize = 24.sp)
            }
        }
        Spacer(modifier = Modifier.width(12.dp))
        Column(modifier = Modifier.weight(1f)) {
            Text(
                text = item.name,
                style = MaterialTheme.typography.bodyMedium.copy(fontSize = 15.sp),
                fontWeight = FontWeight.SemiBold,
                color = MaterialTheme.colorScheme.onSurface
            )
            Spacer(modifier = Modifier.height(2.dp))
            Text(
                text = "消耗 ${item.costPoints} 积分",
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.onSurfaceVariant
            )
        }
        if (item.affordable) {
            PillButton(text = "送出", onClick = onClick)
        } else {
            Text(
                text = "积分不足",
                style = MaterialTheme.typography.labelMedium,
                color = MaterialTheme.colorScheme.error
            )
            Spacer(modifier = Modifier.width(8.dp))
            PillButton(text = "送出", enabled = false, onClick = onClick)
        }
    }
}

@Composable
private fun InteractionLoadingBlock() {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 32.dp),
        contentAlignment = Alignment.Center
    ) {
        CircularProgressIndicator()
    }
}

@Composable
private fun InteractionEmptyBlock() {
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 32.dp),
        contentAlignment = Alignment.Center
    ) {
        Text(
            text = "暂时没有可以送出的礼物",
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.onSurfaceVariant
        )
    }
}

@Composable
private fun InteractionErrorBlock(
    message: String,
    onRetry: () -> Unit
) {
    Column(
        modifier = Modifier
            .fillMaxWidth()
            .padding(horizontal = 20.dp, vertical = 24.dp),
        horizontalAlignment = Alignment.CenterHorizontally
    ) {
        Text(
            text = message,
            style = MaterialTheme.typography.bodyMedium,
            color = MaterialTheme.colorScheme.error
        )
        Spacer(modifier = Modifier.height(10.dp))
        PillButton(text = "重试", onClick = onRetry)
    }
}
