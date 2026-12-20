// Translations for ConfSimPanel.jsx (shared keys such as 'variant', 'Run comparison' and 'early / late' live in
// HtfSimPanel.js / TrailSimPanel.js).
export default {
  ru: {
    'Entry confirmation on the live bar': 'Подтверждение входа на живой свече',
    'Wait {delay}': 'Ожидание {delay}',
    '{n} replayed trades ({e} independent events), baseline net {total}, avg {avg}': '{n} переигранных сделок ({e} независимых событий), база нетто {total}, средн. {avg}',
    '⚠️ replay reproduces the stored exit on {m}/{n} trades': '⚠️ переигровка воспроизводит записанный выход на {m}/{n} сделках',
    'not replayable': 'нельзя переиграть',
    'skipped': 'пропущено',
    'effect': 'эффект',
    'filter': 'фильтр',
    'later entry': 'поздний вход',
    '90% interval': '90% интервал',
    'helps on every pair with 5+ trades': 'помогает на каждой паре с 5+ сделками',
    'Wait': 'Ожидание',
    'All waits': 'Все ожидания',
    'Net of {fee}% fee per trade · {n} taken trades · {tests} rules tried (about 1 in 10 looks good by chance) · nothing applied': 'Нетто после комиссии {fee}% за сделку · {n} взятых сделок · проверено правил: {tests} (примерно одно из десяти выглядит хорошо случайно) · ничего не применяется',
    'The bot enters at the close of the signal bar. This replays the taken trades on the stored 1m / 5m / 15m candles: once entering at that close, once after a wait at the price of that moment, with the same SL and TP, under rules such as "skip if price already drifted against the entry by 0.25 of the stop distance" or "enter only if price is in favour". Trades are pooled over pairs, and the A- and U-track signals of one bar count as one event. effect = variant net PnL minus baseline over the same trades (filter = what the skipped trades would have earned, later entry = what the new entry price costs). ✅ needs a gain in BOTH halves and a 90% interval above zero, ❌ the opposite, 🟨 mixed, ⬜ fewer than 30 events: no verdict. Only trades inside the stored candle window can be replayed (1m about a month, 5m about six weeks, 15m about four months), so re-run it every few weeks. Measurement only: nothing is applied.':
      'Бот входит по закрытию сигнальной свечи. Здесь взятые сделки проигрываются на сохранённых свечах 1m / 5m / 15m: один раз со входом по этому закрытию, другой — после ожидания по цене того момента, с теми же SL и TP, по правилам вроде «пропустить, если цена уже ушла против входа на 0.25 дистанции стопа» или «входить, только если цена в нашу сторону». Сделки объединены по парам, A- и U-сигналы одной свечи считаются одним событием. Эффект = нетто варианта минус база на тех же сделках (фильтр = что заработали бы пропущенные сделки, поздний вход = во сколько обходится новая цена входа). ✅ — плюс в ОБЕИХ половинах и 90% интервал выше нуля, ❌ — наоборот, 🟨 — по-разному, ⬜ — меньше 30 событий: вердикта нет. Переиграть можно только сделки внутри окна сохранённых свечей (1m около месяца, 5m около полутора, 15m около четырёх), поэтому запускать раз в несколько недель. Только измерение: ничего не применяется.',
    'Positive numbers here come from a few dozen trades: wait for ⬜ to turn into ✅ before building anything. Also in Discord: !confsim.': 'Плюсы здесь получены на паре десятков сделок: дождаться, пока ⬜ станет ✅, прежде чем что-то строить. Также в Discord: !confsim.',
  },
  ka: {
    'Entry confirmation on the live bar': 'შესვლის დადასტურება ცოცხალ სანთელზე',
    'Wait {delay}': 'ლოდინი {delay}',
    '{n} replayed trades ({e} independent events), baseline net {total}, avg {avg}': '{n} გადათამაშებული გარიგება ({e} დამოუკიდებელი მოვლენა), ბაზა ნეტო {total}, საშ. {avg}',
    '⚠️ replay reproduces the stored exit on {m}/{n} trades': '⚠️ გადათამაშება ინახავს ჩაწერილ გასვლას {m}/{n} გარიგებაზე',
    'not replayable': 'ვერ გადაითამაშება',
    'skipped': 'გამოტოვებული',
    'effect': 'ეფექტი',
    'filter': 'ფილტრი',
    'later entry': 'გვიანი შესვლა',
    '90% interval': '90% ინტერვალი',
    'helps on every pair with 5+ trades': 'ეხმარება ყველა წყვილზე 5+ გარიგებით',
    'Wait': 'ლოდინი',
    'All waits': 'ყველა ლოდინი',
    'Net of {fee}% fee per trade · {n} taken trades · {tests} rules tried (about 1 in 10 looks good by chance) · nothing applied': 'ნეტო {fee}% საკომისიოს შემდეგ · {n} აღებული გარიგება · შემოწმებულია {tests} წესი (დაახლოებით ათიდან ერთი შემთხვევით გამოიყურება კარგად) · არაფერი გამოიყენება',
    'The bot enters at the close of the signal bar. This replays the taken trades on the stored 1m / 5m / 15m candles: once entering at that close, once after a wait at the price of that moment, with the same SL and TP, under rules such as "skip if price already drifted against the entry by 0.25 of the stop distance" or "enter only if price is in favour". Trades are pooled over pairs, and the A- and U-track signals of one bar count as one event. effect = variant net PnL minus baseline over the same trades (filter = what the skipped trades would have earned, later entry = what the new entry price costs). ✅ needs a gain in BOTH halves and a 90% interval above zero, ❌ the opposite, 🟨 mixed, ⬜ fewer than 30 events: no verdict. Only trades inside the stored candle window can be replayed (1m about a month, 5m about six weeks, 15m about four months), so re-run it every few weeks. Measurement only: nothing is applied.':
      'ბოტი შედის სასიგნალო სანთლის დახურვისას. აქ აღებული გარიგებები თამაშდება შენახულ 1m / 5m / 15m სანთლებზე: ერთხელ ამ დახურვისას შესვლით, მეორედ ლოდინის შემდეგ იმ მომენტის ფასით, იგივე SL და TP-ით, წესებით როგორიცაა „გამოტოვე, თუ ფასი უკვე წავიდა შესვლის საწინააღმდეგოდ სტოპის დისტანციის 0.25-ით“ ან „შედი მხოლოდ თუ ფასი ჩვენს სასარგებლოდაა“. გარიგებები გაერთიანებულია წყვილებზე, ერთი სანთლის A- და U-სიგნალები ითვლება ერთ მოვლენად. ეფექტი = ვარიანტის ნეტო მინუს ბაზა იმავე გარიგებებზე (ფილტრი = რას გამოიმუშავებდა გამოტოვებული გარიგებები, გვიანი შესვლა = რა ჯდება ახალი შესვლის ფასი). ✅ — პლუსი ორივე ნახევარში და 90% ინტერვალი ნულზე მაღლა, ❌ — პირიქით, 🟨 — შერეული, ⬜ — 30-ზე ნაკლები მოვლენა: ვერდიქტი არ არის. გადათამაშდება მხოლოდ შენახული სანთლების ფანჯარაში მოხვედრილი გარიგებები (1m დაახლოებით თვე, 5m დაახლოებით ექვსი კვირა, 15m დაახლოებით ოთხი თვე), ამიტომ გაუშვით რამდენიმე კვირაში ერთხელ. მხოლოდ გაზომვა: არაფერი გამოიყენება.',
    'Positive numbers here come from a few dozen trades: wait for ⬜ to turn into ✅ before building anything. Also in Discord: !confsim.': 'აქ პლუსები რამდენიმე ათეულ გარიგებაზეა მიღებული: სანამ ⬜ არ გახდება ✅, არაფერი ააშენოთ. ასევე Discord-ში: !confsim.',
  },
}
