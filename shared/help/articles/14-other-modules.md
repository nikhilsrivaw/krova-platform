# Other pages

## Escalations
Every time the AI couldn't answer something on its own. (A customer who asks to talk to a person goes to Talk to team instead.) Open ones alert whoever is on staff if nobody acknowledges them for 15 minutes. Press "I have got this", reply to the customer (WhatsApp, Instagram or call), then Resolve with a short note (only your team sees it). You can build an automation for escalations like one you are looking at.

## Feedback (owner and admins; not on the Solo plan)
Sidebar → Feedback. Ask your own questions, by call or on WhatsApp, and see only what was asked and answered.
- New feedback campaign: a name, "Ask by" Call or WhatsApp, your questions in order (up to 8), and who to ask - specific phone numbers (rows of Name and Phone number; paste a list from a sheet), a tag, people quiet for some days, all customers and the other lists. "Start" shows how many it reaches and asks you to confirm.
- By call: KROVA asks the questions one at a time in the person's own language, thanks a busy person and ends, and never sells. Pick the purpose (service 080/022 or promotional 140). Calls are paid from your wallet.
- On WhatsApp: a business can only start a chat with a template Meta has approved, so question 1 is a template you choose (make one on the WhatsApp page, e.g. "Namaste! {{1}} ki class kaisi lag rahi hai? 1 se 5 mein batayiye."). Each reply is kept exactly as typed and the next question is sent in the chat, then a thank-you. "stop" ends it. With specific numbers, fill each {{1}}, {{2}} of the template beside every number. Meta charges for the template message.
- Opening line (calls): the first thing the person hears, e.g. "Namaste, main Sunrise Classes se Priya bol rahi hoon, aapka feedback lena tha." Question 1 follows it. Left empty, the call says "Hello, this is (business name from Settings), calling for your feedback."
- {name} in a question is the name written beside that number, left out when there is none.
- Upload a list: with "Specific phone numbers", press "Upload a list (CSV or Excel)" - any columns in any order, one of them the phone number (a Google Sheet: File → Download → CSV). KROVA finds the phone column (a parent/guardian/WhatsApp column first; pick another if it chose wrong), shows how many people it found and every line it skipped with why (not a number, or a number Excel shortened to 9.87E+09 - format that column as Text), and puts one phone on two lines (two children, one parent) together as one person with both names. Choose which column fills each box beside the number. Every other column can be said in your message or questions as {Column name}, e.g. "{Student name} ki {Batch} class kaisi lag rahi hai?". "Sample file" shows the layout. Nothing is sent until you start the campaign.
- Answers: pick a campaign on the left to see its questions, the average of question 1 as a 1 to 5 rating, how many answered, the 5 to 1 star spread, and each person's answers in their own words. Make question 1 a rating ("1 se 5 mein kitna denge?") for the average to mean something.
- Call campaigns with "Asks your questions (feedback)" on the Voice page show here too.

## Signals [memory]
What's worth knowing right now, depending on your business: overdue follow-ups, uncollected reports, refunds owed, delivery risk, WhatsApp account health, a rising share of chats handed to the team. Dismiss, or "Create an automation" for signals like it. [memory]
Read from conversations: complaints, churn risk, praise, competitor mentions, and for product businesses feature requests and bugs. [memory]

## Orders and Catalogue
Orders page (Orders & products feature): orders from your Shopify store, so the AI can answer "where is my order". Connect Shopify with a webhook (Shopify Admin → Settings → Notifications → Webhooks, topics orders/create, orders/updated, orders/cancelled, plus checkouts/create and checkouts/update for abandoned carts) and paste its secret. Connect Shiprocket (email and password) to check delivery status and catch failed delivery attempts. COD orders can be confirmed on WhatsApp.
Catalogue page: what you sell - import from your WhatsApp catalogue, upload a CSV, or add by hand.

## Taking an order in a chat
The AI can also take an order itself on calls, WhatsApp or Instagram, or cancel an unpaid one, once you tick it in Settings → What the AI can do for customers. It names the products from your Catalogue page, repeats the order and total back, and places it only after the customer says yes - with a payment link on WhatsApp or as cash on delivery.
Conversations → open a chat → "Take order" (also inside the customer panel, and in the phone app chat: "Take an order"). Needs two features on (Settings → Features): Orders & products, and Price list & payments - both are on from the start for "You sell products" businesses - plus products with a price on the Catalogue page.
- Find a product, press Add, set how many with - and +. The total shows as you go. Prices come from your Catalogue page; you can't type a different price.
- Choose "Send payment link" or "Cash on delivery", add a note if you like (size, address, gift wrap), and place the order.
- Payment link: a Razorpay link for the total goes on WhatsApp, naming what was ordered. The order is made only if the link could be made. When the customer pays, the order turns "paid" by itself, your order automations run, and if the customer came from a Meta ad, Meta is told about the purchase. Money recorded by hand on the Ledger for it does the same.
- Cash on delivery: the order is saved as confirmed, so KROVA's COD confirmation message and call don't go to this customer.
- The order appears on the Orders page with a number like WA-1A2B3C.
- If the customer hasn't written in 24 hours, WhatsApp needs an approved template with two variables (amount, link) - you're asked to pick one.
- A team member who isn't allowed to take payments (Team page) only sees Cash on delivery.
- The customer gets one WhatsApp message with each item and its price, the total, and your return and refund policy from the Business Card ("Cancel, return and refund"), with the payment link below it. For Cash on delivery the same summary goes on its own, if they wrote in the last 24 hours. Fill in that Business Card field - Indian e-commerce rules expect buyers to be told the price breakdown and the return policy.
- What you may not sell this way: WhatsApp's rules don't allow medicines, medical devices, test kits, thermometers or supplements to be sold in a chat, whatever licence you hold, and selling them can get your number restricted. Fees for services (a consultation, a scan, a test done at your lab) are fine.
- Razorpay keeps its fee from each paid link - about 2% plus GST on that fee, UPI included (check your Razorpay plan). Cash on delivery has no gateway fee.
- An order that came as a WhatsApp cart (or a chat order whose link was lost): on the Orders page, an unpaid order shows "Payment link" - it sends a link for the order's total, and the order turns paid by itself once paid. Shopify and WooCommerce orders don't get one; they are paid through their own store.

## Properties
Your listings (price, status, RERA number). The AI quotes price and availability only from here.

## Claims and Cases
Claims: track a warranty or insurance claim until it closes; customers can be updated when its status changes. Cases: one per client with status and next hearing; the AI answers only from what you record.

## Analytics
Not on the Solo plan (the Dashboard summary is). AI performance (approval rate, edits, rejections - whether it is safe to move from Draft to Act mode), response speed, the trust report, team performance, receivables aging and promise-keeping.

## Mobile app
KROVA has a mobile app view with "Ask KROVA" (owner and admins), where you can ask anything about your own business in Hindi, Hinglish or English and get an answer from KROVA's records: money owed and received, a customer by name or number (their messages, promises, bookings, orders, calls, notes), bookings, walk-in tokens, orders, leads, quotations, calls, escalations, signals, campaigns, AI replies, the team's work and the voice wallet - for today, last week, last month or any dates you name. For example "aaj kya pending hai?", "pichhle mahine business mein kya hua?", "Sharma ji ka kya scene hai?". It never guesses: what KROVA doesn't record (like expenses or profit) it says it doesn't track.
