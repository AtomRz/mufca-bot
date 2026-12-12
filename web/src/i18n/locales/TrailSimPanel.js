// Translations for TrailSimPanel.jsx (shared keys such as 'variant' and 'trades' live in HtfSimPanel.js).
export default {
  ru: {
    'Trailing stop': 'Трейлинг-стоп',
    'current exits: {n} taken trades, net {total}, avg {avg}': 'текущие выходы: {n} взятых сделок, нетто {total}, средн. {avg}',
    '⚠️ replay differs from the backtest on {m}/{n} trades': '⚠️ переигровка расходится с бэктестом на {m}/{n} сделках',
    'gain vs current': 'прирост к текущему',
    'better / worse': 'лучше / хуже',
    'top-5 share': 'доля топ-5',
    'All raw triggers (robustness)': 'Все сырые триггеры (проверка устойчивости)',
    'Slippage, % per trailing fill': 'Проскальзывание, % на исполнение трейла',
    'After TP1 the bot banks half, moves the stop and waits for the fixed TP2. This replays the taken trades with a trailing stop on the second half instead (best excursion minus m × ATR, with or without TP2, 20 or 40 bars) and compares the net PnL (fee per trade, slippage on trailing fills) with the recorded exits in the older 60% and the newest 40% of the history. ✅ = more money than the current exits in BOTH windows, ❌ = less in both, 🟨 = mixed. top-5 share = the part of the gain made by the five best trades: a gain made of a few runners is not a rule. Measurement only: nothing is applied.':
      'После TP1 бот фиксирует половину, двигает стоп и ждёт фиксированный TP2. Здесь взятые сделки проигрываются с трейлинг-стопом на второй половине (лучший ход минус m × ATR, с TP2 или без, 20 или 40 баров), а чистая прибыль (комиссия за сделку, проскальзывание на трейле) сравнивается с записанными выходами в старых 60% и новых 40% истории. ✅ = больше, чем у текущих выходов, В ОБОИХ окнах, ❌ = меньше в обоих, 🟨 = по-разному. Доля топ-5 = часть прироста от пяти лучших сделок: прирост из нескольких «бегунов» — не правило. Только измерение: ничего не применяется.',
    'Net of {fee}% fee per trade and {slip}% slippage on trailing fills · early window = oldest {pct}% of the bars · nothing applied': 'Нетто после комиссии {fee}% за сделку и проскальзывания {slip}% на трейле · раннее окно = старые {pct}% баров · ничего не применяется',
    '🔗 Beats the current exits on every pair of the same timeframe': '🔗 Обыгрывает текущие выходы на каждой паре одного таймфрейма',
    'No variant beats the current exits in both windows on every pair of a timeframe.': 'Ни один вариант не обыгрывает текущие выходы в обоих окнах на каждой паре таймфрейма.',
    'A trail has to be amended on the exchange after every bar and holds trades longer: re-run on live trades before building it. Also in Discord: !trailsim.': 'Трейл нужно переставлять на бирже после каждого бара, и сделки держатся дольше: перед внедрением перепроверить на живых сделках. Также в Discord: !trailsim.',
  },
  ka: {
    'Trailing stop': 'ტრეილინგ სტოპი',
    'current exits: {n} taken trades, net {total}, avg {avg}': 'მიმდინარე გასვლები: {n} აღებული გარიგება, ნეტო {total}, საშ. {avg}',
    '⚠️ replay differs from the backtest on {m}/{n} trades': '⚠️ გადათამაშება ბექტესტისგან განსხვავდება {m}/{n} გარიგებაზე',
    'gain vs current': 'სხვაობა მიმდინარესთან',
    'better / worse': 'უკეთესი / უარესი',
    'top-5 share': 'ტოპ-5 წილი',
    'All raw triggers (robustness)': 'ყველა ნედლი ტრიგერი (მდგრადობის შემოწმება)',
    'Slippage, % per trailing fill': 'სლიპეიჯი, % ტრეილის შესრულებაზე',
    'After TP1 the bot banks half, moves the stop and waits for the fixed TP2. This replays the taken trades with a trailing stop on the second half instead (best excursion minus m × ATR, with or without TP2, 20 or 40 bars) and compares the net PnL (fee per trade, slippage on trailing fills) with the recorded exits in the older 60% and the newest 40% of the history. ✅ = more money than the current exits in BOTH windows, ❌ = less in both, 🟨 = mixed. top-5 share = the part of the gain made by the five best trades: a gain made of a few runners is not a rule. Measurement only: nothing is applied.':
      'TP1-ის შემდეგ ბოტი ნახევარს აფიქსირებს, სტოპს ამოძრავებს და ფიქსირებულ TP2-ს ელოდება. აქ აღებული გარიგებები თამაშდება მეორე ნახევარზე ტრეილინგ სტოპით (საუკეთესო სვლა მინუს m × ATR, TP2-ით ან მის გარეშე, 20 ან 40 ბარი), ხოლო წმინდა მოგება (საკომისიო, სლიპეიჯი ტრეილზე) შედარებულია ჩაწერილ გასვლებთან ისტორიის ძველ 60%-სა და ახალ 40%-ში. ✅ = მეტი, ვიდრე მიმდინარე გასვლებით, ორივე ფანჯარაში, ❌ = ნაკლები ორივეში, 🟨 = შერეული. ტოპ-5 წილი = მოგების ნაწილი, რომელიც ხუთმა საუკეთესო გარიგებამ მოიტანა. მხოლოდ გაზომვა: არაფერი გამოიყენება.',
    'Net of {fee}% fee per trade and {slip}% slippage on trailing fills · early window = oldest {pct}% of the bars · nothing applied': 'ნეტო {fee}% საკომისიოს და {slip}% სლიპეიჯის შემდეგ · ადრეული ფანჯარა = ბარების უძველესი {pct}% · არაფერი გამოიყენება',
    '🔗 Beats the current exits on every pair of the same timeframe': '🔗 სჯობს მიმდინარე გასვლებს ერთი ტაიმფრეიმის ყველა წყვილზე',
    'No variant beats the current exits in both windows on every pair of a timeframe.': 'არც ერთი ვარიანტი არ სჯობს მიმდინარე გასვლებს ორივე ფანჯარაში ტაიმფრეიმის ყველა წყვილზე.',
    'A trail has to be amended on the exchange after every bar and holds trades longer: re-run on live trades before building it. Also in Discord: !trailsim.': 'ტრეილი ბირჟაზე ყოველი ბარის შემდეგ უნდა გადაინაცვლოს და გარიგებები უფრო დიდხანს რჩება: დანერგვამდე გადაამოწმეთ ცოცხალ გარიგებებზე. ასევე Discord-ში: !trailsim.',
  },
}
