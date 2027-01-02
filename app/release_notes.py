"""Version, build number and release notes, shown in Help → What's New.

Add a new entry at the top of RELEASES for every package you share, and bump `version` in pyproject.toml
(scripts/package.sh names the zip after it). Keep the notes high level: what changed for the person using the app.
"""
from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

RELEASES: list[dict] = [
    {
        "version": "0.25.6",
        "build": 80,
        "date": "2027-01-02",
        "title": "A backup source for Litecoin",
        "highlights": [
            ("Litecoin keeps syncing when its usual source is down", "Coldbook reads Litecoin from litecoinspace.org. When that site doesn't answer, or has stopped following the network, the sync now uses BlockCypher instead and goes back by itself once the site works again. There is nothing to set up. While it is in use, BlockCypher sees the Litecoin addresses that are looked up, as litecoinspace.org does."),
        ],
        "fixes": [
            "If litecoinspace.org answers with data that is hours old, Coldbook no longer takes it as your current balance.",
        ],
    },
    {
        "version": "0.25.5",
        "build": 79,
        "date": "2027-01-01",
        "title": "A calm message when there's no internet",
        "highlights": [
            ("No internet connection", "When the connection is down, a sync now says just that, next to when you last synced. Your balances stay as they were, no coin shows an error, and it doesn't count as a failed sync. Coldbook looks for the connection every few minutes and syncs by itself when it's back."),
        ],
        "fixes": [
            "When only one service can't be reached, its message now says so in plain words, such as \"Couldn't connect to mempool.space\", instead of a technical error.",
        ],
    },
    {
        "version": "0.25.4",
        "build": 78,
        "date": "2026-12-31",
        "title": "Moves between your own accounts show what moved",
        "highlights": [
            ("Self-transfers show the amount", "In the dashboard's transactions, a move between your own accounts now shows the coins that moved and their value, with the network fee in its own column. Open the row to see which account they left and which they reached."),
        ],
        "fixes": [
            "Performance counted coins moved to an account you had just added as a loss: the emptied account dropped to zero and the new one was left out. The two now cancel out, and only the network fee and price changes are left.",
        ],
    },
    {
        "version": "0.25.3",
        "build": 77,
        "date": "2026-12-27",
        "title": "Emergency packet: a clear note on the phone",
        "highlights": [],
        "fixes": [
            "On a phone, Open on the Emergency packet plugin only reloaded the Plugins page. It now says that the packet opens only on your computer, and why.",
        ],
    },
    {
        "version": "0.25.2",
        "build": 76,
        "date": "2026-12-27",
        "title": "The top menu keeps its labels on Home",
        "highlights": [],
        "fixes": [
            "On Home, the names in the top menu disappeared and only the icons were left. They now stay, the same as on every other page. To make room, Sync now shows as its icon when space is short.",
        ],
    },
    {
        "version": "0.25.1",
        "build": 75,
        "date": "2026-12-26",
        "title": "Emergency packet: clearer when something is refused",
        "highlights": [],
        "fixes": [
            "Adding your accounts from Copilot Money could stop the page from saving, because Copilot's own account ids looked like private keys.",
            "When a box looks like recovery words or a private key, the page now marks it, saves everything else, and has a button to clear it. Before, nothing more was saved and the page was hard to leave.",
            "Short everyday entries, such as where things are kept, are no longer taken for recovery words when they stand next to each other.",
            "If the page closes itself while you're typing, what you typed is saved once you enter the emergency password again.",
        ],
    },
    {
        "version": "0.25.0",
        "build": 74,
        "date": "2026-12-27",
        "title": "An emergency packet for someone you trust",
        "highlights": [
            ("Emergency packet", "A new plugin helps you write down what someone would need if you couldn't act: first steps, your accounts, how to get in and who to call. Turn it on in Settings → Plugins."),
            ("Two codes open it", "It becomes one encrypted file. Any two of three codes open it in a web browser, without the internet, Coldbook or this computer. One code alone opens nothing."),
            ("Accounts filled in", "The list starts from the accounts Coldbook already knows, without amounts. Home reminds you when the packet is out of date."),
            ("Practice first", "Make a practice packet with made-up contents and let them try it on their own computer."),
        ],
        "fixes": [],
    },
    {
        "version": "0.24.0",
        "build": 73,
        "date": "2026-12-26",
        "title": "Real estate has its own page",
        "highlights": [
            ("Real estate", "A new page next to Accounts brings each home together: its value, the mortgage and payoff date, your equity, property tax and what it costs you. On a phone it's under More."),
            ("More than one property", "Pick one from the list at the top. A home can have several loans, and one without a loan still gets its value and costs."),
            ("Properties moved out of Settings", "Add and edit your homes on the new page. Only the RentCast key stays in Settings → Net worth."),
            ("Shorter loan panel", "A mortgage on the Accounts page now shows its payoff date and a link to the new page. Car loans and other loans stay there in full."),
        ],
        "fixes": [
            "The loan charts were empty until you resized the window. They're now drawn as soon as the loan opens.",
            "With two loans on one home, the cost of owning counted the interest of only one of them.",
        ],
    },
    {
        "version": "0.23.2",
        "build": 72,
        "date": "2026-12-26",
        "title": "Earlier balances, brought back",
        "highlights": [],
        "fixes": [
            "Accounts you update by hand in Copilot Money get their earlier balances back even when Copilot itself remembers only the latest one.",
        ],
    },
    {
        "version": "0.23.1",
        "build": 71,
        "date": "2026-12-26",
        "title": "Property tax by the county's year",
        "highlights": [
            ("The county's tax year", "Payments now count toward the tax year they belong to. In California that runs from July to June, so December and April pay the same bill. Choose another tax year in Settings → Net worth → Properties."),
            ("See the payments", "Open the list of property tax payments Coldbook found, to check that none is missing. It also says when you paid more than the bill, as with a supplemental bill."),
        ],
        "fixes": [
            "Restarting Coldbook no longer pushes the next automatic sync back by an hour.",
            "Words under Paid to that match no payee no longer hide the payments Coldbook finds by itself.",
            "When RentCast can't place an address, Coldbook now says to check the street.",
        ],
    },
    {
        "version": "0.23.0",
        "build": 70,
        "date": "2026-12-26",
        "title": "What your home really costs",
        "highlights": [
            ("Property tax, found for you", "Coldbook finds your property tax payments among your transactions. With a RentCast key it also looks up past tax bills and assessed values in public records. You can type in a bill as well, and yours always wins."),
            ("Cost of owning", "Under a mortgage linked to a home you now see what the home costs a month: interest, property tax, insurance and HOA dues, with the tax year by year and as a share of the home's value."),
            ("Since you bought it", "The rise in the home's value next to the interest and property tax paid so far."),
            ("Insurance and HOA dues", "Enter them for each home in Settings → Net worth → Properties. Insurance payments are found among your transactions too."),
        ],
        "fixes": [
            "Home estimates are now checked shortly after Coldbook starts, so they stay current when it's restarted every day.",
        ],
    },
    {
        "version": "0.22.0",
        "build": 69,
        "date": "2026-12-26",
        "title": "See your mortgage through to the end",
        "highlights": [
            ("When is it paid off?", "Open a loan on the Accounts page and choose Add loan details: the rate, your minimum payment and what you pay extra toward principal. You get the payoff date, the interest still to come, how each payment splits, and what the extra saves. Add how the loan started to compare with its original schedule. It works for loans you keep by hand and for ones from Copilot Money or Plaid."),
            ("What if you paid more?", "Type a larger monthly extra or a single payment to see the new payoff date and the interest it saves. Nothing is saved or paid."),
            ("Your equity", "Link the loan to a home under Properties to see your equity, how much of the home's value you owe, and how much came from your down payment, your payments and the market."),
            ("How it went so far", "Principal and interest year by year, worked out from the balances Coldbook knows. For a loan that comes from Copilot you can add balances from old statements."),
        ],
        "fixes": [
            "An account you update by hand in Copilot Money now keeps its earlier balances. Before, each sync kept only the newest one. Balances Coldbook recorded for its daily history are brought back.",
        ],
    },
    {
        "version": "0.21.0",
        "build": 68,
        "date": "2026-12-24",
        "title": "Copilot changes from your phone",
        "highlights": [
            ("Copilot opens before a sync", "Tags and transactions you change in Copilot on your phone reach Coldbook through the Copilot app on your Mac. When that app is closed, a sync now opens it in the background and waits a moment for new data. It works when you sync from your phone, and while Copilot is locked: its Touch ID request can pop up on the Mac, and you can ignore it. Switch it off on Copilot's card in Settings → Plugins."),
            ("See how fresh Copilot's data is", "Home and Settings show when Copilot's data on your Mac was last refreshed."),
        ],
        "fixes": [
            "A sync that runs while Copilot is reorganizing its data reads it again, so accounts can't go missing.",
        ],
    },
    {
        "version": "0.20.0",
        "build": 67,
        "date": "2026-12-24",
        "title": "USDT and USDC on your Ledger",
        "highlights": [
            ("Tether and USDC on your Ledger", "Coldbook now reads the USDT and USDC on your Ledger's Ethereum accounts. Each gets its own card on Home, counts as cash in your totals, and belongs to the same owner as the Ethereum account it sits on. There is nothing to set up: press Sync now."),
            ("Their transfers too", "USDT and USDC coming in and going out appear under Transactions. This uses the same free Blockscout key as your Ethereum transactions (Settings → Sync and data). Without a key you still get the balance."),
            ("Fake tokens stay out", "Only the real USDT and USDC count. Any other token sent to your address is ignored, and so are the empty transfers scammers use to plant look-alike addresses."),
        ],
        "fixes": [],
    },
    {
        "version": "0.19.3",
        "build": 66,
        "date": "2026-12-24",
        "title": "Filters that open on the phone",
        "highlights": [],
        "fixes": [
            "On a phone, the Accounts, Categories and Tags filters on Transactions opened out of sight at the end of the list, so tapping them seemed to do nothing. They now open as a sheet above the tab bar.",
            "The same filters on Spending no longer open with their top cut off.",
            "On a phone or tablet, the keyboard comes up only when you tap the search box in a filter.",
        ],
    },
    {
        "version": "0.19.2",
        "build": 65,
        "date": "2026-12-22",
        "title": "More room for your transactions",
        "highlights": [
            ("Add transaction is a button", "On Accounts → Transactions, the form now stays out of the way until you press Add transaction, then slides down. Add saves and folds it away. Add and enter another keeps it open with the same account and day, for typing in several."),
        ],
        "fixes": [],
    },
    {
        "version": "0.19.1",
        "build": 64,
        "date": "2026-12-21",
        "title": "Home without crypto",
        "highlights": [
            ("Only what you use", "Without a wallet or Coinbase, Home leaves out the crypto total, the holdings chart and the crypto transactions, and starts with your net worth. They appear as soon as you add some."),
            ("Ask Coldbook in the tour", "The guided tour now has a stop for Ask Coldbook, the plugin that answers questions about your own data."),
            ("Setup guide for one more thing", "Open the setup guide again from Help to add a single part, such as Coinbase. It marks what is already set up, starts with nothing ticked, and never changes or removes what you have."),
        ],
        "fixes": [],
    },
    {
        "version": "0.19.0",
        "build": 63,
        "date": "2026-12-21",
        "title": "A guided tour and a setup guide",
        "highlights": [
            ("Guided tour", "A walk through every page: it points at each part and says what it's for. Start it from Help → Getting started, all at once or one page at a time."),
            ("Setup guide", "A new install now opens a step-by-step guide. Tick what you want to track, such as hardware wallets, Coinbase, bank accounts, a home, metals or a business, and it takes you through only those. Skip any step, stop, and pick up later where you were."),
            ("Try it with sample data", "Before you've added anything, the tour offers made-up sample data, so there's something to look at. Your own data stays separate."),
        ],
        "fixes": [
            "Home's first card now helps with every kind of account, not only a Ledger.",
        ],
    },
    {
        "version": "0.18.0",
        "build": 62,
        "date": "2026-12-21",
        "title": "Coldbook for Canada",
        "highlights": [
            ("United States or Canada", "A new install asks where you live. Settings → Country changes it later. Copies already in use stay on the United States, and nothing changes for them."),
            ("Everything in Canadian dollars", "In Canada, net worth, Spending, Budgets and Performance add up in Canadian dollars, and accounts kept in CAD count. Crypto and metal prices are converted at the exchange rate, with the Bank of Canada's daily rate for past days."),
            ("Canadian banks through Plaid", "The Plaid plugin offers Canadian banks when your country is Canada. Bank files, Excel, metals, properties and read-only crypto wallets work there too."),
            ("Left out for now", "Coinbase, buying, Taxes and Copilot Money are hidden in Canada. Home has a link to ask for Coinbase support. Switching countries deletes nothing: what was hidden comes back when you switch back."),
        ],
        "fixes": [
            "Sync now works when your only connection is a bank linked through Plaid.",
        ],
    },
    {
        "version": "0.17.0",
        "build": 61,
        "date": "2026-12-21",
        "title": "Update with one click",
        "highlights": [
            ("Update now", "When a new version is out, press Update now on Home or in Help → What's New. Coldbook downloads it, checks it, backs up your database, swaps its files and restarts. It asks for your password or passkey first."),
            ("Goes back by itself", "The new version is tried out before anything is replaced. If it still doesn't start, the old version and your database come back, and Home tells you."),
            ("This one by hand", "Versions before 0.17.0 don't have the button yet, so update to this one with Install Coldbook, as before."),
        ],
        "fixes": [
            "Stop server now really stops it when Coldbook starts at log in: macOS used to take the stop for a crash and could start it again.",
        ],
    },
    {
        "version": "0.16.0",
        "build": 60,
        "date": "2026-12-21",
        "title": "Know when there's an update",
        "highlights": [
            ("New version notice", "When a newer Coldbook is out, Home says so, and Help → What's New shows the download and the steps to update. Close the notice and it stays away until the next version."),
            ("Checked once a day, off if you like", "The app asks GitHub for the latest version number, sending nothing about you or your data, and never installs anything by itself. Settings → Sync and data → Updates has a switch and Check now."),
        ],
        "fixes": [],
    },
    {
        "version": "0.15.1",
        "build": 59,
        "date": "2026-12-21",
        "title": "Clearer sends in Activity",
        "highlights": [
            ("See where a send stands", "A send Coinbase is still clearing now says so in Trade → Activity. If it is still clearing after 10 minutes, Activity reminds you that Coinbase may be waiting for you to verify your identity by email or in its app, since Coinbase doesn't tell the app about that check."),
            ("Open the send on the blockchain", "Once Coinbase broadcasts a send, its Activity entry links to it on the block explorer (mempool.space for Bitcoin) and shows the start and end of the transaction id."),
        ],
        "fixes": [],
    },
    {
        "version": "0.15.0",
        "build": 58,
        "date": "2026-12-21",
        "title": "Unlock with your Apple Watch",
        "highlights": [
            ("Unlock with this Mac", "A new choice in Settings → Security. Once it's on, the lock screen and Confirm it's you get an Unlock with this Mac button, and macOS approves it the way other Mac apps do: Touch ID, a double-click on your Apple Watch's side button when the lid is closed, or your Mac's password. Passkeys can't use the Apple Watch (macOS asks for the Mac's password for them), so this is the way to unlock with the Watch."),
            ("Only on the Mac itself", "The button works only in a browser on the Mac, never from your phone, because the prompt appears on the Mac. It's off until you turn it on."),
            ("Run the installer once", "This update adds a small macOS library, so run Install Coldbook again after updating. Until then the new setting says so."),
        ],
        "fixes": [],
    },
    {
        "version": "0.14.5",
        "build": 57,
        "date": "2026-12-20",
        "title": "Ethereum syncs again",
        "highlights": [
            ("Ethereum balances always update", "Blockscout, the free service the app used for Ethereum, stopped answering apps without a key, so Ethereum failed every sync. Balances now come from public Ethereum nodes, with automatic switching between three of them, and need no key."),
            ("Ethereum transactions with a free key", "To keep loading new Ethereum transactions for Taxes and Activity, create a free key at dev.blockscout.com and paste it in Settings → Sync and data. Without one, the app only warns you when the balance changes, and loads the missed transactions as soon as a key is added."),
        ],
        "fixes": [],
    },
    {
        "version": "0.14.4",
        "build": 56,
        "date": "2026-12-20",
        "title": "Anthropic sign-in in two clicks",
        "highlights": [
            ("Anthropic sign-in in two clicks", "The easiest way to start with Ask Coldbook. In Settings → Plugins → Ask Coldbook, pick Anthropic sign-in, press Install ant, then Sign in, and approve in the tab that opens. No key to copy, no terminal."),
            ("Expired sign-in? One click", "When the sign-in runs out, the Ask panel says so and offers Sign in again right there."),
            ("Who pays, said plainly", "Both the sign-in and an API key are paid from your Claude Console (API) credits, not from a Claude Pro or Max subscription."),
        ],
        "fixes": [],
    },
    {
        "version": "0.14.3",
        "build": 55,
        "date": "2026-12-19",
        "title": "Lists keep going as you scroll",
        "highlights": [
            ("No more Show more", "Accounts → Transactions now loads the next transactions by itself as you scroll down, so you can keep scrolling through your whole history. The crypto transactions and Coinbase lists on Home and the sales list on Taxes work the same way."),
        ],
        "fixes": [],
    },
    {
        "version": "0.14.2",
        "build": 54,
        "date": "2026-12-19",
        "title": "Ask Coldbook",
        "highlights": [
            ("Ask Coldbook", "A new optional plugin (Settings → Plugins) adds an Ask button to every page. Ask a question about your own data, such as why your net worth changed this quarter, what you spent most on last month, how your budgets are going or which crypto lots turn long term soon, and Anthropic's Claude answers from Coldbook's own figures, with your own API key, or with the Anthropic sign-in you made on this computer with the ant command (no key to paste). It only reads: it can't change, buy or send anything."),
            ("You see what was sent", "Each answer shows which lookups it used, what it cost, and under What was sent exactly what left your computer. Keys, wallet addresses, xpubs, transaction hashes, property addresses and metal locations are never sent."),
            ("Costs under control", "Pick the model, set a monthly cap (it starts at $20), and choose how long conversations are kept on this computer (90 days unless you change it). It works on this computer only, unless you allow it from your phone."),
        ],
        "fixes": [],
    },
    {
        "version": "0.14.1",
        "build": 53,
        "date": "2026-12-19",
        "title": "Metals move to the Accounts page",
        "highlights": [
            ("A Metals tab on Accounts", "Your coins and bars now live on the Accounts page, on a Metals tab next to Accounts and Transactions: their value, adding and editing items, invoices and their documents, the count sheet, CSV import and export, and updating values from PCGS. Nothing about your items changed; they only moved."),
            ("Settings keeps the setup", "Settings → Precious metals now holds only the setup: the names behind your location codes, the PCGS token, and platinum and palladium prices."),
            ("Straight from Home", "Open Precious metals in the net worth breakdown on Home and a link takes you to the Metals tab."),
            ("Print with names, one step", "Print with location names on the Metals tab asks for your password or passkey, then opens the count sheet with names, without a trip to Settings first."),
        ],
        "fixes": [],
    },
    {
        "version": "0.13.0",
        "build": 51,
        "date": "2026-12-18",
        "title": "Coin values from PCGS and invoice documents",
        "highlights": [
            ("PCGS price guide", "Settings → Precious metals can fill in market estimates for graded coins from the PCGS price guide, with a token from a free PCGS account (kept in your keychain). A PCGS coin is looked up by its certificate number; any other graded coin by its PCGS coin number and grade. Look up one coin from its form, or update all at once: identical coins share a lookup, PCGS's daily allowance is respected, and an estimate you typed yourself is never replaced."),
            ("Invoice documents", "Each invoice on the Invoices card can hold its PDF or photo. Documents are kept inside Coldbook's database, so every backup carries them, and open with one click."),
            ("Add and Edit open in view", "+ Add item and Edit now open the form at the top of the inventory, scroll to it and put the cursor in its first field, instead of opening below a long list."),
        ],
        "fixes": [],
    },
    {
        "version": "0.12.1",
        "build": 50,
        "date": "2026-12-18",
        "title": "Location names stay hidden",
        "highlights": [
            ("Codes only in lists", "Location pickers, filters and the inventory list now always show the code (HV1), never what it stands for. Names appear only in Settings → Precious metals → Locations and on the printed list with names."),
            ("Password every time", "Show names now asks for your password or passkey every time, even right after you sign in or confirm something else. The names hide again after five minutes, when you click Hide names or when you leave the page."),
        ],
        "fixes": [
            "Right after signing in, Show names opened without asking, and the names then appeared in every location picker.",
        ],
    },
    {
        "version": "0.12.0",
        "build": 49,
        "date": "2026-12-18",
        "title": "Graded coins and hidden locations",
        "highlights": [
            ("Graded coins", "Settings → Precious metals can now hold certified coins one holder at a time: year and mintmark, grading service, grade exactly as on the label (MS64+), certificate number and your own tag. The same certificate can't be entered twice. Presets for US gold before 1933 ($20, $10, $5 and $2.50) use exact troy-ounce weights."),
            ("Melt and market value", "A coin can carry your own market estimate, with its date and source. It replaces melt plus premium and no longer moves with spot. The summary shows the metal's melt value beside the total, and flags estimates over a year old."),
            ("Unknown costs stay unknown", "Pieces without a cost are counted in ounces and value, but not in the gain. The summary says how many pieces have no cost recorded, instead of counting them as $0."),
            ("Invoices", "Each item can point to a dealer invoice and line, with the invoice's own wording and price per piece. An Invoices card adds them up by invoice and match. Invoice prices are evidence only: they never become what you paid."),
            ("Location codes", "Items now carry a short location code, like HV1. What it stands for is kept in your computer's keychain, not in the database, backups, CSV files or the printed list. Showing or changing the names asks for your password or passkey. Older plain-text locations can be turned into codes in one step."),
            ("CSV import and export", "Export the inventory to CSV, or import a list after a preview that shows new rows, rows already in the inventory and rows with a problem. Importing the same file twice adds nothing."),
        ],
        "fixes": [
            "A gross weight typed as the pure weight (so purity was applied twice) is now pointed out under the weight and in the list.",
            "The sample data's Gold Eagles were entered at 1 oz gross and showed 8% less gold than they hold.",
        ],
    },
    {
        "version": "0.11.0",
        "build": 48,
        "date": "2026-12-18",
        "title": "A Coinbase Business account",
        "highlights": [
            ("Business keys", "Settings → Coinbase has a new, optional Coinbase Business account with its own View, Trade and Transfer keys, for a business that has its own Coinbase login. Settings checks each key with Coinbase and refuses one made in your own login."),
            ("Its own account everywhere", "Once its View key is saved, the business account syncs with the rest and shows on the Coinbase card and in Settings → Ownership. Buy and Recurring can spend its cash, and Receive and Send have a Coinbase account switch. It only sends to Ledger accounts of its own owner."),
            ("Taxes", "The business account is a wallet of its own on the Taxes page. A send from your Coinbase to the business account (inside Coinbase, with no blockchain transfer) now counts as a transfer that keeps its cost basis, not as income."),
            ("Primary can change hands", "When Primary stops being the business's and becomes yours, set its new owner in Settings → Ownership. Then, in Taxes → Method & imports, say who owned it before and their last day. History up to that day stays in their books."),
        ],
        "fixes": [],
    },
    {
        "version": "0.10.6",
        "build": 47,
        "date": "2026-12-18",
        "title": "Sends from Personal stay yours on Taxes",
        "highlights": [],
        "fixes": [
            "Moving coins from your Personal portfolio into Primary so you can send them no longer counts on Taxes as giving them to the business. When you send them on as yours, they keep their purchase and the send no longer shows as missing a cost basis.",
        ],
    },
    {
        "version": "0.10.5",
        "build": 46,
        "date": "2026-12-18",
        "title": "Bitcoin sync works again",
        "highlights": [],
        "fixes": [
            "Syncing Bitcoin and Litecoin stopped with \"name 'ASSETS' is not defined\" after 0.10.3. Fixed, and older Ledger transactions get their corrected prices on the next sync.",
        ],
    },
    {
        "version": "0.10.4",
        "build": 45,
        "date": "2026-12-18",
        "title": "Name your tax wallets",
        "highlights": [
            ("Wallets on the Taxes page", "Taxes → Method & imports lists every wallet the tax books keep apart, where its history comes from, its coins and its dates."),
            ("Rename a Coinbase login", "A statement from another Coinbase login used to land in a wallet called \"Coinbase (2nd login)\" with no way to change it. Rename it after its account holder: later statements from that login go to the new name, and your owner rules follow. Importing a statement from a new login now asks for a name right away."),
            ("Merge two wallets", "When two imported wallets are really one account, Merge folds one into the other. It warns you first, because their coins then share one first-in, first-out queue."),
        ],
        "fixes": [
            "Coins bought in 2026 on a third or later Coinbase login now count as covered on Form 8949, like the second login's.",
        ],
    },
    {
        "version": "0.10.3",
        "build": 44,
        "date": "2026-12-18",
        "title": "Clearer missing cost basis, and entries you can edit",
        "highlights": [
            ("Edit what you entered", "On Taxes → Needs your input, each purchase you entered has an Edit button next to Remove. A deposit you have fully covered keeps its card, with its amount, date and transaction ID, marked Covered by your entries, and it shows under its owner as well as under All."),
            ("Why a deposit asks for less than arrived", "When some of a deposit is matched to coins you sent earlier to a wallet outside Coldbook, its card now says how much arrived, how much was matched and when you sent it. Only the rest needs your entry."),
        ],
        "fixes": [
            "Bitcoin values for dates before 2022 used a weekly price, which could be days off (a Dec 21, 2020 deposit was valued at Dec 17's price). They now use the price for that hour. Older Ledger transactions are priced again at your next sync.",
            "Filling one deposit in two or more parts no longer counts your first entry twice, so Left to fill is right and the form stays until the whole amount is covered.",
        ],
    },
    {
        "version": "0.10.2",
        "build": 43,
        "date": "2026-12-17",
        "title": "Calmer plugins, folding cards and pinned periods",
        "highlights": [
            ("Plugins, one switch each", "Settings → Plugins lists each plugin with its icon, a short description and a switch. Turning one on shows its warning first; once it's on, its settings open below it. Turning one off says what happens before it does."),
            ("Fold Coinbase and Transactions", "On Home, click the Coinbase or Transactions title to fold that card away. Coldbook remembers which ones you folded."),
            ("Pin the periods on Performance", "Pin while scrolling keeps the 1W to All tiles at the top of the screen, so you can scroll through what moved and still pick another period without losing your place."),
        ],
        "fixes": [
            "The Show demo data button has more room above it.",
        ],
    },
    {
        "version": "0.10.1",
        "build": 42,
        "date": "2026-12-17",
        "title": "Manual accounts move to the Accounts page",
        "highlights": [
            ("One place for accounts you keep by hand", "Manual accounts from Settings → Net worth, like a pension, are now regular accounts on the Accounts page. They moved by themselves with their whole balance history, their Mine or business share, their past on Performance and their reminder, so net worth doesn't change. Properties and precious metals stay under Net worth."),
            ("Balance reminders for any account", "Any account on the Accounts page can remind you to update its balance after a month, 3 months, 6 months or a year (Edit → More options). When it's due, the account says so and the dashboard lists it with a link straight to it."),
        ],
        "fixes": [
            "Undo this import now asks first, and says how many rows it will remove.",
        ],
    },
    {
        "version": "0.10.0",
        "build": 41,
        "date": "2026-12-17",
        "title": "Link banks through your own Plaid account",
        "highlights": [
            ("Plaid bank connections (plugin)", "A new optional plugin in Settings → Plugins links your own bank, card and loan logins through Plaid, using your own free Plaid developer account. Balances and up to 2 years of transactions come in by themselves, and the accounts show up on the Accounts page and in net worth. You sign in to your bank on Plaid's own page, so Coldbook never sees your bank password, and your Plaid keys stay in your system's key store."),
            ("Setup help and Trial limits", "The plugin's card walks you through making a Plaid account, trying it on Plaid's test banks first, and moving to your real banks. It explains the free Trial plan: 10 bank logins for the life of the account, removing one doesn't give the slot back, and Reconnect repairs a login without using a new one. A counter shows how many this Coldbook has used."),
            ("Your edits are kept", "Plaid's accounts and transactions are yours to edit. Categories are filled in from your past choices or Plaid's own category, and each sync only updates the date, amount and pending state, so your categories, payees, notes, tags and splits stay."),
        ],
        "fixes": [],
    },
    {
        "version": "0.9.6",
        "build": 40,
        "date": "2026-12-17",
        "title": "Bank statement downloads",
        "highlights": [
            ("OFX, QFX and QBO files", "Accounts → Import now reads the transaction downloads most banks and card issuers offer (\"Quicken\", \"QuickBooks\" or \"Money\" format), with every account in the file and its ending balance. Each transaction keeps the bank's own id, so importing the same month again, or an overlapping one, adds nothing twice. Accounts are named after the bank and the last 4 digits of the account number, never the whole number."),
            ("Which account is this?", "Before importing, the Check step lists each account in the file and lets you send it to one of your accounts instead of a new one. Coldbook remembers the choice, so the next download from that account goes to the same place without asking. Remembered matches are listed under Import, each with a Reset."),
            ("Apple Card exports", "An Apple Card CSV (Wallet → Apple Card → Card Balance → Export Transactions, or card.apple.com) is recognized: purchases come in as money out, the merchant as the payee, and Apple's category with it. Citi card CSVs are recognized as cards too."),
        ],
        "fixes": [],
    },
    {
        "version": "0.9.5",
        "build": 39,
        "date": "2026-12-17",
        "title": "Your whole Copilot history",
        "highlights": [
            ("Copilot history is kept", "The Copilot Mac app keeps only recent months on disk, and Coldbook used to drop a transaction once Copilot's copy let it go. Now Coldbook keeps every Copilot transaction it has seen. A row is removed only when it was deleted in Copilot or at the bank, or when a pending charge posts."),
            ("Import older history", "Export your transactions from Copilot (iPhone: Settings → Account → Export your transactions) and choose the file under Settings → Plugins → Copilot Money → Import older history. Each account in the file goes to its Copilot account here, with its category, tags and note, and anything already here is skipped. An account Coldbook doesn't have can go to a new closed account, or be skipped. Undo is under Accounts → Import. After that, the regular sync keeps adding new transactions, and when Copilot's copy shows a transaction you imported, Coldbook takes it over instead of adding it twice."),
        ],
        "fixes": [],
    },
    {
        "version": "0.9.4",
        "build": 38,
        "date": "2026-12-17",
        "title": "Buy USDC and Tether",
        "highlights": [
            ("USDC and Tether in Buy", "Buy and Recurring now offer USDC and Tether (USDT) next to your coins. USDC is a straight conversion from US dollars: Coinbase swaps them one for one, right away and normally for free, and Coldbook refuses it if Coinbase ever asks for more than a 1% fee. Tether is bought on its own order book, with USD or USDC, like any coin."),
            ("Counted as cash", "Tether you hold at Coinbase now counts as cash, like USD and USDC: in the Coinbase card, the cash limit warning and net worth. Both stay at Coinbase; they can't be sent to a Ledger from here."),
        ],
        "fixes": [],
    },
    {
        "version": "0.9.3",
        "build": 37,
        "date": "2026-12-16",
        "title": "Backups and sync warnings",
        "highlights": [
            ("Automatic backups", "Coldbook now saves a copy of your data to the data/backups folder once a week and keeps the last 8, so there is always a recent copy to go back to. It's on by default; switch it off in Settings → Sync and data."),
            ("Downloading a backup asks who you are", "A backup holds everything you've stored, so Download backup now asks for your password or passkey first, like a buy or a send does."),
            ("A warning when sync keeps failing", "If a coin, Coinbase, Copilot Money or your Excel workbook fails three syncs in a row, Home shows a warning next to the sync status. Hover it to see why. It clears itself once a sync works again."),
        ],
        "fixes": [
            "Home and Taxes started twice when opened, so a few things ran double: on Taxes, the D key (discreet mode) switched on and straight back off.",
            "On narrow phones, the coin switch of the Holdings chart pushed Home a few pixels wider than the screen.",
            "A category that a split line uses is no longer removed when Copilot Money or a linked workbook drops it; it stays, as yours.",
        ],
    },
    {
        "version": "0.9.2",
        "build": 36,
        "date": "2026-12-16",
        "title": "Holdings from Copilot Money",
        "highlights": [
            ("What your investment accounts hold", "With the Copilot Money plugin's transactions on, each brokerage and retirement account from Copilot now lists its funds and stocks on the Accounts page: shares, price, value, and cost and gain where Copilot has them. They're locked and refresh with every sync. The account's balance is still Copilot's, so net worth doesn't change: whatever the holdings don't cover shows as cash."),
            ("How each fund did", "Performance has a new Funds and stocks list built from Copilot's daily history of each holding. It shows what each price did to the shares you held at the start of the period, so buying more shares isn't counted as a gain. A fund with no history that far back is marked New."),
        ],
        "fixes": [],
    },
    {
        "version": "0.9.1",
        "build": 35,
        "date": "2026-12-16",
        "title": "Split transactions",
        "highlights": [
            ("Split a transaction", "One payment can now be spread over several categories, like a store run that's partly groceries and partly household things. Open a transaction and choose Split, give each line a category and an amount, and the last line takes whatever is left, so the lines always add up to exactly the whole amount. The transaction itself, and your account balance, stay as they were."),
            ("Counted where it belongs", "Spending, budgets and the CSV files count each line in its own category, and filtering the Transactions list by a category finds the split transactions that have a line in it. Transactions from Copilot or a linked workbook can be split too: the split is yours, kept in Coldbook."),
        ],
        "fixes": [],
    },
    {
        "version": "0.9.0",
        "build": 34,
        "date": "2026-12-15",
        "title": "Budgets",
        "highlights": [
            ("Monthly budgets", "Spending has a new Budgets switch. Give a category a monthly amount and see, for any month, what's spent, what's left, and whether you're ahead of pace, with a line on each bar for today. Subcategories roll up into their category, and the six months before are shown next to each budget with their average."),
            ("Change without rewriting history", "A changed budget applies from the month you're looking at onward, so earlier months keep the budget they had. Rollover, if you want it, carries what was left (or overspent) into the next month, starting from the month you pick."),
            ("Start from Copilot", "With the Copilot Money plugin and its transactions on, Copy from Copilot brings in Copilot's budgets as a starting point, which you then change here."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.23",
        "build": 33,
        "date": "2026-12-15",
        "title": "Smoother page switches",
        "highlights": [],
        "fixes": [
            "Switching pages no longer blinks twice. The page heading shows at once, and the gray placeholders only appear if loading takes longer than a moment, so usually the numbers simply appear in their cards. The full entrance still plays the first time you open Coldbook.",
        ],
    },
    {
        "version": "0.8.22",
        "build": 32,
        "date": "2026-12-15",
        "title": "A steadier top menu",
        "highlights": [
            ("The menu stays put", "Moving between pages on a computer no longer redraws the top menu. It stays where it is while the page below changes, and the highlight slides over to the tab you picked. This works in current Chrome, Edge, Safari, Firefox and Zen; older browsers just load the page, without the menu fading in again."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.21",
        "build": 31,
        "date": "2026-12-14",
        "title": "A new top menu on the computer",
        "highlights": [
            ("A new top menu", "On a computer, every page now has the same frosted menu bar at the top: Home, Accounts, Spending, Performance and Taxes, with the page you're on lit up, then the theme, discreet, help, lock and settings buttons, and Sync now on the dashboard. It stays at the top while you scroll. In a narrow window the page names shrink to icons."),
            ("Sync status pill", "The sync status is now a small pill under the menu, with a colored dot (green when up to date, orange while syncing, red if it failed), and it lines up with the edge of the cards."),
        ],
        "fixes": [
            "The sync status no longer sticks out past the right edge of the cards.",
        ],
    },
    {
        "version": "0.8.20",
        "build": 30,
        "date": "2026-12-14",
        "title": "Send button fix",
        "highlights": [],
        "fixes": [
            "When Send says \"Ready to send\" for coins you already moved into Primary, the Send button now works after you tick the address check. In 0.8.19 it stayed gray.",
        ],
    },
    {
        "version": "0.8.19",
        "build": 29,
        "date": "2026-12-14",
        "title": "Clearer sends of Personal coins",
        "highlights": [],
        "fixes": [
            "Send now says plainly that Personal coins can be sent: Coinbase only sends from the Primary portfolio, so they just need to be moved there first. Once you have moved them, Send says \"Ready to send\" with the amount and when you moved it, instead of asking for the move again, and you no longer tick \"I moved these coins\" for that amount.",
        ],
    },
    {
        "version": "0.8.18",
        "build": 28,
        "date": "2026-12-14",
        "title": "Faster pages",
        "highlights": [],
        "fixes": [
            "Pages and buttons no longer take seconds to respond when your computer is busy. The server that starts at log in was set to run as a low-priority background job, so the system slowed it down whenever other apps were working. It now runs at normal priority. Run the installer again once to apply this (Install Coldbook.command on a Mac, Install Coldbook.cmd on Windows).",
        ],
    },
    {
        "version": "0.8.17",
        "build": 27,
        "date": "2026-12-14",
        "title": "Trade activity in date order",
        "highlights": [],
        "fixes": [
            "Trade → Activity now lists moves, buys and sends together, newest first. Before, moves always came first, so a new buy could sit below older moves and look missing.",
        ],
    },
    {
        "version": "0.8.16",
        "build": 26,
        "date": "2026-12-14",
        "title": "Advanced Trade buys show as coin buys",
        "highlights": [],
        "fixes": [
            "Coinbase → All activity now shows a recurring or Advanced Trade buy as the coin you bought (for example \"Bought +0.0638 BTC\" with its dollar value). Coinbase lists each such order twice, once for the coin and once for the dollars paid, and Coldbook sometimes showed the dollar side instead, as \"Bought −2,985 USD\", so the buy looked missing.",
        ],
    },
    {
        "version": "0.8.15",
        "build": 25,
        "date": "2026-12-14",
        "title": "No more stuck buys and sends",
        "highlights": [],
        "fixes": [
            "If the connection to Coinbase drops while you buy or send, Coldbook now checks Coinbase for it a moment later instead of leaving it stuck as working or pending. If Coinbase has it, Coldbook follows it as usual. If Coinbase never received it after 15 minutes, it is marked failed and stops counting toward your daily limits. Nothing is ever bought or sent twice.",
            "A move between Coinbase portfolios whose answer was lost now shows \"Check Coinbase\" instead of an error, and turns into Moved once the next sync finds it. Coldbook no longer retries a move, since Coinbase has no way to tell a retry from a second move.",
            "Adding or removing a wallet account now asks for your password (or passkey), like changing Coinbase keys does. Wallet accounts decide where sends can go.",
        ],
    },
    {
        "version": "0.8.14",
        "build": 24,
        "date": "2026-12-14",
        "title": "Coldbook on your phone",
        "highlights": [
            ("Phone access", "Open Coldbook from your iPhone or Android phone over Tailscale. The installer now asks if you want this and walks you through it, or turn it on any time in Settings → Plugins → Phone access: it checks Tailscale, shares Coldbook with one click and shows QR codes for the phone app and your Coldbook address. Coldbook finds this computer's Tailscale name itself and lets in only that name (plus any you allow), never Tailscale Funnel. Off until you turn it on."),
            ("Made for phones", "On a phone, the header no longer hides under the clock and notch, and a labeled tab bar at the bottom takes you to Home, Accounts, Spending and Performance. More holds Taxes, Trade, Settings, Help, light or dark mode and Lock now."),
        ],
        "fixes": [
            "Opening Coldbook through Tailscale no longer shows \"Invalid host header\".",
            "Passkeys now work from your phone over Tailscale. Each passkey works at the address it was added on.",
        ],
    },
    {
        "version": "0.8.13",
        "build": 23,
        "date": "2026-12-13",
        "title": "Type the name to delete an account",
        "highlights": [
            ("A safer Delete", "Deleting an account on the Accounts page now asks you to type its name first, and says what goes with it: its transactions, dated balances and holdings. To keep an account's history, close it instead."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.12",
        "build": 22,
        "date": "2026-12-13",
        "title": "Steadier start after an update",
        "highlights": [],
        "fixes": [
            "The first start after an update can take a minute while your computer checks the new files. Coldbook now waits up to two minutes and shows a \"Starting\" note instead of an error.",
            "Clicking Coldbook again while it's still starting no longer stops and restarts it.",
            "Updates now prepare Coldbook's code right away, so the first start after an update is quicker. On a Mac, re-run Install Coldbook once to get this.",
        ],
    },
    {
        "version": "0.8.11",
        "build": 21,
        "date": "2026-12-13",
        "title": "Deleting tagged transactions",
        "highlights": [],
        "fixes": ["Deleting a transaction that has a tag (or several at once) no longer fails with \"Something went wrong\"."],
    },
    {
        "version": "0.8.10",
        "build": 20,
        "date": "2026-12-13",
        "title": "Past balances count in Performance",
        "highlights": [
            ("Track an account by its balance alone", "Add an account on the Accounts page with its balance as of a past date, then update the balance now and then, each with its own date. Coldbook now draws those balances into your history, so Performance shows how the account changed over 1M, 3M, 1Y and more, without entering a single transaction. Changing or removing a dated balance, or a transaction, redraws that account's past too; nothing else is touched."),
        ],
        "fixes": ["The switch for Coldbook's starter categories now reads \"Hide Coldbook's categories\" while they're shown."],
    },
    {
        "version": "0.8.9",
        "build": 19,
        "date": "2026-12-13",
        "title": "Fewer duplicate categories with Copilot",
        "highlights": [
            ("Only the categories you use", "When all your accounts come from Copilot Money, Coldbook's own starter categories that no transaction uses are hidden from the filters, pickers and Spending, so you see Copilot's categories without look-alike duplicates. Nothing is deleted: add an account of your own and they come back, or turn on \"Show Coldbook's categories\" in the Categories window."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.8",
        "build": 18,
        "date": "2026-12-13",
        "title": "Transactions filters, like Spending",
        "highlights": [
            ("Pick several at once on Transactions", "Accounts > Transactions now has the same Accounts, Categories and Tags menus as Spending: tick as many as you like (No category included), see each choice as a chip, and remove it with one click. A link from Spending now carries all your filters, not just one of each."),
            ("A Transfers total", "Next to Money in and Money out, a Transfers tile adds up the money that moved between accounts (transfers and trades). It was always left out of money in and out; now you can see how much."),
        ],
        "fixes": ["A long category or tag name stays inside its field instead of spilling out of the box.",
                  "Copilot categories drawn with an Apple Genmoji show a dot in their color instead of a red question mark (Genmoji pictures can only be drawn by Apple's apps)."],
    },
    {
        "version": "0.8.7",
        "build": 17,
        "date": "2026-12-12",
        "title": "Clearer gains and drops",
        "highlights": [
            ("Crypto gains and drops per coin", "Performance's Biggest gains and Biggest drops now show one line per coin: what the price did to the coins you held at the start, across all your wallets. Moving coins between wallets, buying and selling no longer hide the market move."),
        ],
        "fixes": ["A percentage is shown only when the starting value is big enough to compare with, so a tiny starting value no longer produces a percentage in the millions.",
                  "Large numbers on Performance stay inside their boxes."],
    },
    {
        "version": "0.8.6",
        "build": 16,
        "date": "2026-12-12",
        "title": "Windows launch fix",
        "highlights": [],
        "fixes": ["On Windows, Coldbook opens again after installing and from its shortcut. It used to wait on \"Opening Coldbook\" and never open."],
    },
    {
        "version": "0.8.5",
        "build": 15,
        "date": "2026-12-12",
        "title": "What's New fix",
        "highlights": [],
        "fixes": ["What's New in Help opens again (the 0.8 notes broke it)."],
    },
    {
        "version": "0.8.4",
        "build": 14,
        "date": "2026-12-12",
        "title": "Spending filters",
        "highlights": [
            ("Filter by several at once", "On the Spending page, pick several accounts, categories and tags, each "
                                          "with a search box, for any period including your own dates. Every total, "
                                          "chart, list and CSV file follows. A top-level category includes its "
                                          "subcategories, and No category finds the uncategorized ones. Active "
                                          "filters show as chips you can remove one by one."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.3",
        "build": 13,
        "date": "2026-12-12",
        "title": "Wallet moves out of gains and drops",
        "highlights": [
            ("Moves aren't gains or losses", "A crypto wallet emptied or opened during the period is tagged on the "
                                             "Performance page and no longer listed under Biggest gains or Biggest "
                                             "drops: its change is coins moving between your accounts."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.2",
        "build": 12,
        "date": "2026-12-12",
        "title": "Performance: wallet moves and leaving accounts out",
        "highlights": [
            ("Wallet moves net out", "Moving all your coins from one wallet to a new one no longer shows as a big "
                                     "loss on the old wallet with the new one left out. A crypto wallet that got "
                                     "its first coins during the period is compared from zero."),
            ("Leave an account out", "On the Performance page, open a category and press Leave out to drop an "
                                     "account from every comparison there. Net worth still counts it, and Put back "
                                     "brings it back."),
        ],
        "fixes": [],
    },
    {
        "version": "0.8.1",
        "build": 11,
        "date": "2026-12-12",
        "title": "History fix",
        "highlights": [],
        "fixes": ["Net worth history could stop updating with a database error when older daily prices were "
                  "already saved. It now skips prices it already has."],
    },
    {
        "version": "0.8.0",
        "build": 10,
        "date": "2026-12-12",
        "title": "Copilot transactions, category colors and pickers",
        "highlights": [
            ("Copilot transactions (optional)", "With the Copilot Money plugin on, Settings can also bring in "
                                                "Copilot's transactions, categories and tags. They show on the "
                                                "Transactions and Spending pages, locked, because Copilot stays in "
                                                "charge of them. Copilot's balance history also fills in older net "
                                                "worth history."),
            ("Categories with emoji and colors", "Categories and tags now show as colored pills, readable in both "
                                                 "dark and light themes. Copilot categories keep their own emoji "
                                                 "and colors."),
            ("Search and create categories", "The Category field is a search box. Type a few letters to find a "
                                             "category, or create a new one on the spot with an emoji and a color. "
                                             "The Categories window has Categories and Tags tabs to edit, archive, "
                                             "delete, rename and recolor."),
        ],
        "fixes": ["Add a transaction no longer asks you to choose an account when one is already shown.",
                  "The passkey button in Settings works again on every system."],
    },
    {
        "version": "0.7.0",
        "build": 9,
        "date": "2026-12-12",
        "title": "Accounts, transactions and spending",
        "highlights": [
            ("Accounts you keep yourself", "A new Accounts page, opened from the Accounts button at the top of the "
                                           "dashboard, for bank, card, loan and investment accounts the app can't "
                                           "read on its own. Keep just a balance you update now and then, or write "
                                           "down every transaction and let the balance follow. Investment accounts "
                                           "can list their holdings. Everything counts in net worth, history, "
                                           "Performance and the All, Mine and Entity views."),
            ("Transactions", "Categories with subcategories, tags, pending items, and transfers between your own "
                             "accounts that are never counted as spending. Coldbook remembers the category you gave "
                             "a payee and suggests it next time. Search, filter and change many at once."),
            ("Excel", "Prefer a spreadsheet? Download the template, or export what you have in the same layout. "
                      "Import a workbook once, with a preview first and an Undo afterwards, or link a workbook on "
                      "this computer so Coldbook reads it again at every sync. A linked workbook is only ever read, "
                      "never changed."),
            ("Import any spreadsheet", "A bank export or your own spreadsheet doesn't need to match the template. "
                                       "Coldbook guesses what each sheet and column holds, you correct it on screen "
                                       "and check the result before anything is imported. Save the mapping and the "
                                       "next file with the same headings is recognized."),
            ("AI import helper (optional)", "A plugin in Settings → Plugins, off by default, that can suggest the "
                                            "mapping for a sheet Coldbook can't work out. It uses your own Anthropic "
                                            "API key. It sends the sheet names, the column headings and a few sample "
                                            "rows, with amounts and names masked unless you choose otherwise, and "
                                            "shows you exactly what will be sent first. Nothing is imported without "
                                            "your check."),
            ("Spending", "A new page, opened from the Spending button at the top of the dashboard. It shows income, "
                         "spending, what was left over and your savings rate for this week, month, quarter or year "
                         "(or any dates), compared with the period before or with a year ago. Below: a month-by-month "
                         "chart, where the money went and came from by category, top payees, tags, the largest "
                         "transactions and the cash flow of each account. Any number opens the transactions behind "
                         "it. You can save it as a CSV file or print it."),
        ],
        "fixes": [],
    },
    {
        "version": "0.6.0",
        "build": 8,
        "date": "2026-12-12",
        "title": "Performance: how your net worth moved",
        "highlights": [
            ("Performance", "A new page, opened from the Performance button at the top of the dashboard. It shows how "
                            "your net worth changed over a week, a month, three months, this year, a year and since "
                            "the start, with a chart, the change by category and account, and the biggest gains and "
                            "drops. It follows the All, Mine and Entity switch and Discreet view."),
            ("History", "Coldbook now records the value of everything in your net worth once a day. The first time, it "
                        "also rebuilds earlier days from what it already has: crypto transactions and prices, manual "
                        "account balances and dated property estimates. Everything stays on this computer."),
            ("Like for like", "An account only counts in a change when it has a value on both dates. One that was first "
                              "recorded later is marked New and left out, so starting to track something never shows "
                              "up as a gain. The page says how much of today's total the comparison covers."),
            ("Price or amount", "For crypto, the change is split into what prices did and what buying, selling and "
                                "moving coins did."),
        ],
        "fixes": [],
    },
    {
        "version": "0.5.1",
        "build": 7,
        "date": "2026-12-10",
        "title": "Fixes for net worth, Copilot and the installer",
        "highlights": [],
        "fixes": [
            "Net worth no longer counts a wallet or Coinbase twice when Copilot Money also tracks it. Copilot's copy "
            "of an account Coldbook already syncs can't be switched on, and the Net worth note names every account "
            "you switched off.",
            "When macOS blocks Coldbook from reading the Copilot app's data, the sync now says so and names the "
            "exact Python file to add under Full Disk Access, instead of saying the data wasn't found.",
            "Hovering over \"Couldn't sync …\" under the Sync button now shows why each part failed.",
            "The Mac installer retries setting up start at log in, and no longer stops halfway when macOS refuses it.",
        ],
    },
    {
        "version": "0.5.0",
        "build": 6,
        "date": "2026-12-08",
        "title": "Now called Coldbook, and open source",
        "highlights": [
            ("New name", "The app is now Coldbook. Your data and settings carry over, and keys saved in the "
                         "Keychain or Credential Manager are copied to the new name automatically. Run the installer "
                         "once to replace the old app icon and login agent."),
            ("Demo data", "Settings → Demo data shows the app with made-up sample data, without opening your own "
                          "data or keys. Switching back asks for your password or passkey."),
            ("Before you start", "A one-time welcome page explains that the app is free software used at your own "
                                 "risk and gives no financial, tax or legal advice. The app opens once you accept it."),
            ("Trading switch", "Buys, recurring buys, sends and moves now have a master switch in Settings → Coinbase. "
                               "It's off on new installs; turning it on needs the warning ticked and your password or "
                               "passkey. If you already traded or sent, it stays on for you."),
            ("Plugins", "Copilot Money is now an optional plugin in Settings → Plugins, off by default. If you "
                        "already use it, nothing changes."),
            ("Taxes", "The Taxes page, Help and the CPA export now say clearly that they follow US federal rules "
                      "only and aren't tax advice."),
        ],
        "fixes": [
            "Tax dates use this computer's time zone (it was fixed to US Pacific).",
        ],
    },
    {
        "version": "0.4.0",
        "build": 5,
        "date": "2026-12-08",
        "title": "Runs on Windows too",
        "highlights": [
            ("Windows", "The app now runs on Windows 10 and 11. Keys go in Windows Credential Manager, passkeys use "
                        "Windows Hello, and scripts\\make_shortcut.cmd adds a Start menu shortcut with the app icon. "
                        "GETTING_STARTED.md has a Windows section."),
            ("Start at log on", "On Windows, scripts\\install_autostart.cmd starts the server when you log in, like the "
                                "Mac login agent."),
            ("Wording", "Settings, Help and the lock screen name the right things for your computer: Keychain or "
                        "Credential Manager, Touch ID or Windows Hello, the Dock or the Start menu."),
        ],
        "fixes": [
            "Lock when the computer sleeps now also works on Windows.",
            "Stop server shuts down cleanly on Windows instead of ending the process abruptly.",
            "Copilot Money is hidden on Windows, where there's no Copilot app to read from.",
        ],
    },
    {
        "version": "0.3.0",
        "build": 4,
        "date": "2026-12-07",
        "title": "Password and passkey lock",
        "highlights": [
            ("Lock screen", "The app now opens only after you unlock it with a password or a passkey (Touch ID). "
                            "The first time, it asks you to create a password and gives you a one-time recovery code."),
            ("Auto-lock", "Locks after 1 to 60 minutes away (15 by default) and when the Mac sleeps. Turn either off, "
                          "or lock right away with the lock button or L. Settings → Security."),
            ("Confirm it's you", "Buys, sends, moves, recurring-buy changes, new Coinbase keys and Reset Database ask for "
                                 "your password or passkey again after 5 minutes. Recurring buys still run while locked."),
            ("Forgot password", "Unlock with your passkey, use your recovery code, or run scripts/reset_login.sh in "
                                "Terminal. No email, nothing leaves this Mac."),
        ],
        "fixes": [
            "The app now opens at http://localhost:8787 (passkeys need it). Rebuild the Dock app once with "
            "scripts/make_app.sh so it opens there and can still restart itself after updates.",
            "Pages are no longer kept in the browser's cache, so a locked app shows nothing.",
        ],
    },
    {
        "version": "0.2.1",
        "build": 3,
        "date": "2026-12-07",
        "title": "Smoother, tidier",
        "highlights": [
            ("Hide empty accounts", "A new switch in Settings → Appearance hides accounts at 0 and coin cards where every "
                                    "account is 0. They come back by themselves once they hold something. Off by default."),
            ("Taxes header", "Export for CPA stays on the top row. The newest tax years are one click away and older "
                             "ones sit under Earlier, so the header keeps its size as years are added."),
            ("Motion", "Selections slide between options, buttons press in and spring back, menus and tabs fade in, "
                       "and switching dark and light crossfades. All of it is off when macOS Reduce motion is on."),
        ],
        "fixes": [],
    },
    {
        "version": "0.2.0",
        "build": 2,
        "date": "2026-12-07",
        "title": "Owners, Coinbase portfolios and Help",
        "highlights": [
            ("Ownership", "Mark each account as yours, a business's (with your share in %), or not yours. "
                          "The header switch shows All, only your share (Mine), or one or more owners alone (Entity)."),
            ("Coinbase portfolios", "Keep a second Coinbase portfolio (for example Personal) apart from Primary, "
                                    "each with its own keys. Balances, buys and recurring buys work per portfolio."),
            ("Move between portfolios", "A new Move tab in Trade moves cash or coins between your Coinbase portfolios. "
                                        "Moves are instant, free and not a sale."),
            ("Taxes by owner", "Separate tax books for you and each business, with simple rules to say whose coins "
                               "were whose. Moves between owners keep their cost basis, and the CPA export comes per owner."),
            ("Safer sends", "A send only goes to a Ledger account of the same owner as the coins. Coins you hold for "
                            "someone else can go to accounts marked Not mine."),
            ("Network fee", "The Send tab shows Coinbase's network fee in coin and USD, and All leaves room for it."),
            ("Coin cards", "Full account names (never cut off), owner tags, one row per Coinbase portfolio, and an Edit "
                           "button to put the accounts in your own order."),
            ("Help and What's New", "This page: how each part of the app works, and what changed in each release."),
        ],
        "fixes": [
            "Max in the Move tab now fills in the right currency after you switch From and To.",
            "Coinbase refusing a send for lack of funds now offers the most you can send.",
        ],
    },
    {
        "version": "0.1.0",
        "build": 1,
        "date": "2026-12-06",
        "title": "First shared release",
        "highlights": [
            ("Ledger, read-only", "Bitcoin and Litecoin from public keys (Native SegWit, Taproot, SegWit, Legacy), "
                                  "Ethereum, Solana and XRP from addresses. The app can never move coins off a Ledger."),
            ("Coinbase", "Read-only sync of balances, purchases and activity. Optional Trade and Transfer keys for buys, "
                         "recurring buys (DCA), receiving and sending to your Ledger."),
            ("Taxes", "Cost basis per wallet (FIFO, or HIFO from a date you choose), Form 8949 numbers, rewards income, "
                      "Coinbase statement imports and a ZIP export for your CPA."),
            ("Net worth", "Copilot Money accounts, properties, manual accounts and a gold and silver inventory next to your crypto."),
            ("Mac app", "Dark and light themes, discreet view, a Dock app with its own icon, backups and Reset Database."),
        ],
        "fixes": [],
    },
]


@lru_cache(maxsize=1)
def version() -> str:
    try:
        m = re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
        return m.group(1) if m else RELEASES[0]["version"]
    except OSError:
        return RELEASES[0]["version"]


def about() -> dict:
    v = version()
    cur = next((r for r in RELEASES if r["version"] == v), RELEASES[0])
    return {
        "version": v,
        "build": cur["build"],
        "releases": [{**r, "highlights": [{"title": t, "text": x} for t, x in r.get("highlights", [])],
                      "fixes": list(r.get("fixes", []))} for r in RELEASES],
    }
