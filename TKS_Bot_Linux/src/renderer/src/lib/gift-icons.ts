import coffee from '../assets/coffee.svg'
import noodles from '../assets/noodles.svg'
import gamepad from '../assets/controller.svg'
import cigarette from '../assets/cigarette.svg'
import chocolate from '../assets/chocolate.svg'

export const giftIcons: Record<string, string> = {
  coffee, noodles, gamepad, white_dragon: cigarette, energy_bar: chocolate
}

export const giftIconsByEmoji: Record<string, string> = {
  '☕': coffee, '🍜': noodles, '🎮': gamepad, '🚬': cigarette, '🍫': chocolate
}
