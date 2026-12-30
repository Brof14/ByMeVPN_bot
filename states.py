from aiogram.fsm.state import State, StatesGroup


class BuyFlow(StatesGroup):
    choosing_type = State()
    choosing_period = State()
    waiting_name = State()


class PromoFlow(StatesGroup):
    waiting_code = State()


class AdminFlow(StatesGroup):
    broadcast_content = State()
    broadcast_buttons = State()
    broadcast_button_label = State()
    broadcast_button_url = State()
    broadcast_button_color = State()
    broadcast_confirm = State()
    search_user = State()
    edit_key_days = State()      # waiting for new days value
    edit_key_name = State()      # waiting for new key name (rename)
    grant_key_days = State()     # waiting for days when granting key to user
    grant_key_devices = State()  # choosing device limit for a granted key
    grant_trial_devices = State()  # choosing device limit for an admin trial key
    send_personal_msg = State()  # waiting for message text to send to user
    refund_amount = State()      # waiting for refund amount
    refund_reason = State()      # waiting for refund reason
    refund_confirm = State()     # waiting for manual refund confirmation
    payment_search = State()     # waiting for user ID to search payments
    promo_code = State()         # waiting for promo code name
    promo_type = State()         # waiting for promo type selection
    promo_value = State()        # waiting for discount value
    promo_uses = State()         # waiting for max uses count
    promo_days = State()         # waiting for validity period in days
    promo_edit_uses = State()    # waiting for new max uses value
    ban_reason = State()         # waiting for ban reason
    add_days_value = State()     # waiting for days to add to user
    mass_trial_days = State()    # waiting for days for mass trial
    mass_extend_days = State()   # waiting for days for mass extend
    mass_extend_days_confirm = State()  # require confirmation before mass extension
    giveaway_title = State()     # waiting for giveaway title
    giveaway_prize = State()     # waiting for prize days
    giveaway_winners = State()   # waiting for winner count
    giveaway_duration = State()
    expense_amount = State()
    expense_description = State()
    expense_amount = State()       # waiting for expense amount in whole RUB
    expense_description = State()  # waiting for expense description  # waiting for duration in hours


class EmailAuth(StatesGroup):
    waiting_email = State()      # waiting for user to enter email
    waiting_code = State()       # waiting for user to enter verification code
