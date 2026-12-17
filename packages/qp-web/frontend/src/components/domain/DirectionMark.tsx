/** Trade direction is never colour-only: glyph + word + colour (A-share red = buy/up, green = sell/down). */
export function DirectionMark({ side }: { side: 'BUY' | 'SELL' | 'buy' | 'sell' }) {
  const buy = side === 'BUY' || side === 'buy';
  return (
    <span className="qp-dir" data-dir={buy ? 'up' : 'down'}>
      <span aria-hidden="true">{buy ? '▲' : '▼'}</span>
      <span>{buy ? '买' : '卖'}</span>
    </span>
  );
}
