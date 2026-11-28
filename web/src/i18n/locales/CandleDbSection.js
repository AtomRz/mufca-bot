// Translations for CandleDbSection.jsx (Backup tab).
export default {
  ru: {
    'Candle database': 'База свечей',
    'Gate serves only the last 10 000 candles per timeframe, so the bot keeps its own copy (candles.db). Import fills it with Gate\'s monthly archives — years of history. Every series is first checked against the API bars (prices and volume) and refused if it does not match; existing bars are never overwritten.': 'Gate отдаёт только последние 10 000 свечей на таймфрейм, поэтому бот хранит свою копию (candles.db). Импорт заполняет её месячными архивами Gate — годами истории. Каждая серия сначала сверяется со свечами из API (цены и объём) и отклоняется при расхождении; существующие свечи не перезаписываются.',
    'Import Gate archives': 'Импорт архивов Gate',
    'Stop import': 'Остановить импорт',
    '{done}/{total} series · now {current} · +{rows} bars': '{done}/{total} серий · сейчас {current} · +{rows} свечей',
    'The database is empty — the collector fills it shortly after start-up.': 'База пуста — коллектор заполнит её вскоре после старта.',
    'Pair': 'Пара', 'TF': 'ТФ', 'Bars': 'Свечей', 'From': 'С', 'To': 'По', 'Gaps': 'Пропуски',
    'failed': 'с ошибкой', 'unverified': 'не проверено',
  },
  ka: {
    'Candle database': 'სანთლების ბაზა',
    'Import Gate archives': 'Gate არქივების იმპორტი',
    'Stop import': 'იმპორტის შეჩერება',
    '{done}/{total} series · now {current} · +{rows} bars': '{done}/{total} სერია · ახლა {current} · +{rows} სანთელი',
    'Pair': 'წყვილი', 'TF': 'ტფ', 'Bars': 'სანთლები', 'From': 'დან', 'To': 'მდე', 'Gaps': 'ხვრელები',
  },
}
