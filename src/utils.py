import time
import asyncio
import hashlib
import random
from src.scrapers import eventbrite_links, letsdo_links, classpass_links
from src.scrapers import (
    eventbrite_events,
    dice_events,
    shotgun_events,
    letsdo_events,
    ra_events,
    classpass_events,
)
from src.scrapers import ngo_base
from playwright.async_api import async_playwright
from playwright_stealth import stealth_async
import os
import sqlite3
import signal
from src import bulk_upload


class bcolors:
    HEADER = "\033[95m"
    OKBLUE = "\033[94m"
    OKCYAN = "\033[96m"
    OKGREEN = "\033[92m"
    WARNING = "\033[93m"
    FAIL = "\033[91m"
    ESCAPE = "\033[0m"
    BOLD = "\033[1m"
    UNDERLINE = "\033[4m"

class RateLimited(Exception):
    """Raised when the target responds with HTTP 429."""


class AdaptiveLimiter:
    """Concurrency limiter that backs off when a 429 is seen.

    - On 429: halve the allowed concurrency (min 1) and pause every worker
      for an exponentially growing cooldown.
    - On success: slowly restore concurrency (+1 per `recover_after` successes)
      and reset the backoff once back at full speed.
    """

    def __init__(self, max_workers=1, base_wait=30, max_wait=600, recover_after=5):
        self.max_workers = max(1, max_workers)
        self.limit = self.max_workers
        self.active = 0
        self.base_wait = base_wait
        self.max_wait = max_wait
        self.recover_after = recover_after
        self.consecutive_429 = 0
        self.successes = 0
        self.cooldown_until = 0.0
        self._cond = asyncio.Condition()

    async def wait_cooldown(self):
        while (remaining := self.cooldown_until - time.monotonic()) > 0:
            await asyncio.sleep(remaining)

    async def __aenter__(self):
        async with self._cond:
            await self._cond.wait_for(lambda: self.active < self.limit)
            self.active += 1
        await self.wait_cooldown()
        return self

    async def __aexit__(self, *exc):
        async with self._cond:
            self.active -= 1
            self._cond.notify_all()

    def report_429(self):
        self.consecutive_429 += 1
        self.successes = 0
        self.limit = max(1, self.limit // 2)
        wait = min(self.max_wait, self.base_wait * 2 ** (self.consecutive_429 - 1))
        wait *= random.uniform(1.0, 1.5)
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + wait)
        print(
            f"{bcolors.WARNING}429 received. Concurrency -> {self.limit}, "
            f"pausing {wait:.0f}s{bcolors.ESCAPE}"
        )

    async def report_success(self):
        self.successes += 1
        if self.limit < self.max_workers and self.successes >= self.recover_after:
            self.successes = 0
            async with self._cond:
                self.limit += 1
                self._cond.notify_all()
            print(f"Concurrency restored -> {self.limit}")
        if self.limit == self.max_workers:
            self.consecutive_429 = 0


proxy={"server": "http://0.tcp.in.ngrok.io:19905"}

SCRAPER_MAPPING = {
    "dice_events": dice_events,
    "eventbrite_links": eventbrite_links,
    "eventbrite_events": eventbrite_events,
    "shotgun_events": shotgun_events,
    "letsdo_links": letsdo_links,
    "letsdo_events": letsdo_events,
    "ra_events": ra_events,
    "classpass_links": classpass_links,
    "classpass_events": classpass_events,
    "ngo_base": ngo_base,
}


async def get_text(page, selector):
    element = await page.query_selector(selector)
    return await element.inner_text() if element else ""


async def process_page(
    azure_cosmos, database_name, scraper_name, record, limiter=None
):
    limiter = limiter or AdaptiveLimiter(1)
    url = record["url"]
    print(f"{bcolors.OKGREEN}URL: {url}{bcolors.ESCAPE}")
    try:
        async with async_playwright() as p:
            args=[
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-renderer-backgrounding",
                    "--disable-background-timer-throttling",
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                ]
            # if scraper_name in ["eventbrite_links"]:
            #     browser = await p.chromium.launch(args=args, headless=False, proxy=proxy)
            # else:
            browser = await p.chromium.launch(args=args, headless=False)
            context = await browser.new_context()
            page = await context.new_page()

            async def block_unwanted(route):
                await route.abort()

            await page.route("**/*.{png,jpeg,webp,gif,svg}", block_unwanted)  # Block images
            await page.route("**/*.jpg?*", block_unwanted)  # Block images
            # await page.route("**/*.{woff,woff2,ttf,otf}", block_unwanted)  # Block fonts

            # Apply stealth mode
            if scraper_name in ["letsdo_links", "classpass_links"]:
                wait_until = "networkidle"
            else:
                wait_until = "domcontentloaded"
                await stealth_async(page)

            try:
                # --- Retry navigation (429 => back off and retry) ---
                rate_limited = 0
                attempt = 0
                while True:
                    try:
                        response = await page.goto(url, wait_until=wait_until, timeout=30000)
                        if response is not None and response.status == 429:
                            raise RateLimited(f"429 for {url}")
                        if scraper_name == "eventbrite_events":
                            await page.wait_for_selector("script#__NEXT_DATA__", state="attached", timeout=10000)
                        await limiter.report_success()
                        break  # success
                    except RateLimited:
                        limiter.report_429()
                        rate_limited += 1
                        if rate_limited > 5:
                            # Leave record unprocessed so it is retried later
                            print(f"Still rate limited on {url}; giving up for now")
                            return
                        await limiter.wait_cooldown()
                    except Exception as e:
                        attempt += 1
                        await asyncio.sleep(random.uniform(2, 5))
                        if attempt == 3:  # last try failed
                            print(f"Error navigating to {url}: {e}")
                            record["processed"] = True
                            record["error"] = f"Navigation error: {e}"
                            await azure_cosmos.replace_item(
                                database_name=database_name,
                                container_name=scraper_name,
                                item_id=record["id"],
                                new_item=record,
                            )
                            return  # bail early, cleanup happens in finally
                # await page.screenshot(path=f"screenshots/screenshot_{record['id']}.png", full_page=True)
                # --- Scraper-specific processing ---
                record["processed"] = True
                record["processing"] = False
                record = {k: v for k, v in record.items() if not k.startswith("_")}

                if scraper_process := SCRAPER_MAPPING.get(scraper_name):
                    record = await scraper_process.process(record, page)
                else:
                    print(
                        f"{bcolors.WARNING}No processor found for scraper: {scraper_name}{bcolors.ESCAPE}"
                    )

                # await asyncio.sleep(30)
                print(f"{bcolors.OKBLUE}OUTPUT: {record}{bcolors.ESCAPE}")
                # --- Upload events if needed ---
                if "_links" in scraper_name:
                    await bulk_upload.upload_urls(
                        azure_cosmos,
                        urls=list(set(record["events"])),
                        source_url=record["url"],
                        database_name=database_name,
                        container_name=scraper_name.replace("links", "events"),
                        sheet_name=record["sheet_name"],
                    )
                    record.pop("events", None)

                # --- Save record ---
                await azure_cosmos.replace_item(
                    database_name, scraper_name, record["id"], record
                )

            except Exception as e:
                # catch anything not covered by navigation retries
                print(f"Unexpected error in process_page({url}): {e}")
                record["processed"] = True
                record["error"] = f"Processing error: {e}"
                await azure_cosmos.replace_item(
                    database_name=database_name,
                    container_name=scraper_name,
                    item_id=record["id"],
                    new_item=record,
                )
            finally:
                await context.close()
                await browser.close()
    except Exception as e:
        print(f"Fatal error in process_page({url}): {e}")
        quit()


async def fetch_urls_for_vm(
    azure_cosmos,
    database_name,
    container_name,
    vm_offset=0,
    batch_size=100,
    vm_name="local",
    max_workers=1,
):
    """Fetch a batch of unprocessed URLs and mark them as processing."""
    query = f"SELECT * FROM c WHERE c.processed = false AND (NOT IS_DEFINED(c.processing) OR c.processing = '{vm_name}') OFFSET {vm_offset} LIMIT {batch_size}"
    items = await azure_cosmos.query_items(database_name, container_name, query)

    if not items:
        query = f"SELECT * FROM c WHERE c.processed = false AND (NOT IS_DEFINED(c.processing) OR c.processing = '{vm_name}') OFFSET 0 LIMIT {batch_size}"
        items = await azure_cosmos.query_items(database_name, container_name, query)

    if not items:
        query = (
            f"SELECT * FROM c WHERE c.processed = false OFFSET 0 LIMIT {batch_size//2}"
        )
        items = await azure_cosmos.query_items(database_name, container_name, query)

    semaphore = asyncio.Semaphore(max_workers)

    async def upsert_with_semaphore(item):
        async with semaphore:
            item["processing"] = vm_name
            await azure_cosmos.replace_item(
                database_name, container_name, item["id"], item
            )

    # Lock items for processing concurrently with semaphore
    tasks = [upsert_with_semaphore(item) for item in items]

    # Run all tasks concurrently
    await asyncio.gather(*tasks, return_exceptions=True)

    return [item for item in items]


async def migrate_data_to_cosmos_and_cleanup(
    azure_cosmos, database_name, container_name, sqlite_db_path, batch_size=100
):
    """
    Move data from the SQLite 'events' table to the specified Cosmos container
    using bulk upload and delete the SQLite database afterward.
    """
    try:
        # Connect to SQLite database and fetch data
        conn = sqlite3.connect(sqlite_db_path)
        cursor = conn.cursor()

        cursor.execute("SELECT source_url, url, sheet_name FROM letsdo_events")
        rows = cursor.fetchall()
        print(rows)
        # Divide rows into batches
        total_rows = len(rows)
        print(f"Total records fetched from SQLite: {total_rows}")

        for i in range(0, total_rows, batch_size):
            batch = rows[i : i + batch_size]
            print(f"Processing batch {i // batch_size + 1} with {len(batch)} records.")

            # Prepare items for bulk upload
            valid_items = []
            for source_url, url, sheet_name in batch:
                if source_url and url:  # Validate critical fields
                    hash_key = sheet_name + url
                    item = {
                        "id": hashlib.sha256(hash_key.encode()).hexdigest(),
                        "source_url": source_url,
                        "url": url,
                        "sheet_name": sheet_name or "",  # Default empty string if None
                    }
                    valid_items.append(item)
                else:
                    print(
                        f"Skipping invalid record: source_url={source_url}, url={url}"
                    )

            # Perform bulk upload
            for item in valid_items:
                await azure_cosmos.upsert_item(database_name, container_name, item)

        # Close SQLite connection
        conn.close()

        # Delete SQLite database
        os.remove(sqlite_db_path)
        print(f"SQLite database {sqlite_db_path} deleted successfully.")

    except Exception as e:
        print(f"Error during migration or cleanup: {e}")


async def process_urls_concurrently(
    azure_cosmos,
    scraper_name,
    vm_offset,
    batch_size=100,
    max_workers=1,
    vm_name="local",
):
    print(f"max_workers: {max_workers}")
    """Process URLs fetched from CosmosDB."""
    limiter = AdaptiveLimiter(max_workers)
    async with azure_cosmos.client:
        try:
            while True:
                t1_batch = time.perf_counter()
                # Fetch a batch of URLs for this VM
                records = await fetch_urls_for_vm(
                    azure_cosmos,
                    database_name=os.getenv("DATABASE_ID"),
                    container_name=scraper_name,
                    vm_offset=vm_offset,
                    batch_size=batch_size,
                    vm_name=vm_name,
                    max_workers=max_workers,
                )
                if not records:
                    print("No unprocessed URLs found. Exiting.")
                    raise Exception("No unprocessed URLs found.")
                t2_batch = time.perf_counter()
                print(
                    f"{bcolors.FAIL}Records Fetch: {round(t2_batch-t1_batch, 2)} sec.{bcolors.ESCAPE}"
                )

                async def process_with_semaphore(record):
                    async with limiter:
                        await process_page(
                            azure_cosmos,
                            os.getenv("DATABASE_ID"),
                            scraper_name,
                            record,
                            limiter,
                        )

                # Create tasks with concurrency control
                tasks = [process_with_semaphore(record) for record in records]
                await asyncio.gather(*tasks)

                t3_batch = time.perf_counter()
                print(
                    f"{bcolors.FAIL}Records Fetch: {round(t2_batch-t1_batch, 2)} sec.\nBatch Scrapping: {round(t3_batch-t2_batch, 2)} sec.\nBatch Total: {round(t3_batch-t1_batch, 2)} sec.{bcolors.ESCAPE}"
                )
        except:
            if scraper_name == "letsdo_links" and os.path.exists("Scraper.db"):
                await migrate_data_to_cosmos_and_cleanup(
                    azure_cosmos,
                    os.getenv("DATABASE_ID"),
                    "letsdo_events",
                    "Scraper.db",
                )
