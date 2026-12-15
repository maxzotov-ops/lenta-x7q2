# VinFeed — проста зведена стрічка новин

GitHub Actions кожні ~20 хв збирає джерела з `config.yml`, підсвічує слова на «вінниц…» / «вінниччин…»
і публікує сторінку на GitHub Pages. Сервер і встановлення на комп'ютер не потрібні.

## Запуск (один раз, у браузері)
1. github.com → New repository → назва, напр. `vinfeed`, **Public** (Pages на приватних репо — лише у платних тарифах).
2. Завантажте всі файли цього архіву в репозиторій (Add file → Upload files; папку `.github` теж).
3. Settings → Pages → Source: *Deploy from a branch*, Branch: `main`, папка `/docs` → Save.
4. Actions → «Update feed» → Run workflow (перший запуск вручну; далі за розкладом).
5. Стрічка: `https://<ваш-логін>.github.io/vinfeed/`, RSS: `.../feed.xml`.

## Додати джерело
Редагуйте `config.yml` (приклади html/telegram там закоментовані) — після збереження збірка запуститься сама.
