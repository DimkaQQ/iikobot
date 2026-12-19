# Подключение касс

| Касса | Статус | Что нужно |
|---|---|---|
| iiko | работает | адрес сервера, логин и пароль iikoOffice |
| Poster | работает | токен «Личной интеграции» (Доступ → Интеграции) |
| Syrve | нужен доступ | Server API закрыт, выдаётся по запросу: api@syrve.com (письмо ниже) |
| r_keeper 7 | нужен дилер и лицензии | открытого API через интернет нет. White Server API платный, токен через integrations@rkeeper.ru (письмо ниже). XML-интерфейс есть только на кассовом сервере ресторана, нужна лицензия и сетевой доступ к нему |
| Paloma365 | можно подключить | открытый API: ключ API AUTHKEY в кабинете (Аккаунт и биллинг → Настройки аккаунта). Смены с заказами и оплатами: `changesOut`, справочники: `guide2xml`. Для коммерческого использования нужен договор с Paloma. Мост ещё не написан: нужен тестовый ключ, чтобы сверить поля заказов |
| Quick Resto | нет открытой документации | спросить у поставщика доступ для интеграторов |

## Проверка Poster на настоящем аккаунте

На сервере, где запущен бот:

```
# обычный режим: POSTER_TOKEN в .env
docker compose exec iikobot python -m iikobot.poster --days 7
# режим сервиса: по названию компании, как в «Клиенты сервиса»
docker compose exec iikobot python -m iikobot.poster --days 7 --tenant "Кофейни Тюльпан"
```

Скрипт печатает по дням выручку, как её считает бот, и оплаты из отчёта Poster. Разница больше 1% помечается.
Токен в вывод не попадает.

## Письмо в Syrve (на английском: api@syrve.com)

> Subject: Syrve Server API access for a reporting integration
>
> Hello,
>
> We are Mirelli Studio, the developer of iikobot, an analytics service for restaurants: daily sales reports in Telegram,
> waiter performance, menu ABC analysis and month forecasts. The service already works with iiko Server API
> (OLAP reports v2, corporation/departments, employees, products) and with Poster.
>
> Our clients in Kazakhstan who use Syrve ask us to connect their accounts. We need read-only access to the
> Syrve Server API: authentication, OLAP sales reports, departments, employees and the product list.
> We do not create or change orders.
>
> Could you please send the Server API documentation and tell us how to get access and a test environment?
>
> Kind regards,
> Mirelli Studio
> [контакт: Telegram / телефон / сайт]

## Письмо в r_keeper (integrations@rkeeper.ru)

> Тема: Подключение аналитического сервиса к r_keeper 7
>
> Здравствуйте!
>
> Мы Mirelli Studio, разработчик iikobot: сервиса аналитики для ресторанов (ежедневные отчёты о продажах в Telegram,
> рейтинг официантов, ABC-анализ меню, прогноз месяца). Сервис уже работает с iiko и Poster, рестораны в Казахстане
> просят подключить r_keeper 7.
>
> Нам нужен доступ только на чтение: список закрытых заказов за день с блюдами, суммами, скидками, официантом и
> типом оплаты, а также справочники ресторанов, блюд и сотрудников. Заказы мы не создаём и не меняем.
>
> Подскажите, пожалуйста:
> 1. подходит ли для этого White Server API (GetOrderList и справочники) или есть отдельный интерфейс отчётов;
> 2. какие лицензии нужны со стороны сервиса и со стороны ресторана и сколько они стоят;
> 3. можно ли получить тестовый стенд.
>
> Описание компании и сервиса: [сайт]. Тестового стенда у нас пока нет.
>
> С уважением,
> Mirelli Studio
> [контакт: Telegram / телефон]
