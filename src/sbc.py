import logging
import time
import selenium.common.exceptions as selenium_exceptions
from selenium import webdriver
from selenium.webdriver.common.by import By

import config
from sbc_helpers import (
    navigate_to_sbc, select_upgrades_menu, open_daily_upgrade, presubmit_squad_if_available,
    check_sbc_requirements, submit_squad, claim_rewards, sbc_requirements_popover_visible,
    select_position, is_slot_filled, click_add_player_button,
    set_sorting_and_quality, click_search_button, click_first_add_player,
    build_squad_variable_rarity, build_squad, take_screenshot, wait_for_element, click_when_clickable,
    is_slot_locked, set_sbc_storage, set_rarity, close_active_filter_by_position, use_squad_builder, toggle_ignore_position
)
from utilities import *
from ai_service import AIClient
from scraping import get_sbc_requirements, get_candidate_players

# Initialize AI Client
ai_client = AIClient()

def daily_simple_upgrade(driver, challenge_name, sort_type, quality, position="GK", size = 3):
    """
    Completes a daily simple upgrade challenge that requires only one position of specified quality.

    Args:
        driver: The Selenium WebDriver instance used to interact with the web application.
        challenge_name (str): The name of the simple upgrade challenge to complete.
        sort_type (str): The sorting type to be applied when using the squad builder (e.g., "Lowest Quick Sell").
        quality (str): The quality level of the position required for the challenge (e.g., "Bronze").
        size (int): The number of times the upgrade challenge will be attempted. Defaults to 3.

    This function performs the following steps:
    1. Navigates to the Squad Building Challenges (SBC) section.
    2. Selects the upgrades menu.
    3. For the specified number of attempts (size):
        - Opens the daily upgrade associated with challenge_name.
        - If the upgrade is completable, proceeds to use the squad builder.
        - Sets the sorting and quality for the squad builder based on the provided parameters.
        - Builds the squad and checks for SBC requirements.
        - Submits the squad and claims rewards. This process is repeated twice for the claimRewards step.

    Note:
        Each successful completion of the challenge awards rewards, which are claimed after each submission.
    """
    navigate_to_sbc(driver)
    select_upgrades_menu(driver)
    for i in range(size):
        sbc_completable = open_daily_upgrade(driver, challenge_name)
        if sbc_completable:
            time.sleep(1)  # Allow the SBC an opportunity to load
            
            if presubmit_squad_if_available(driver):
                logging.info(f"'Submit' button clicked without going through squad building steps.")
                continue

            # NEW AI LOGIC
            logging.info("Attempting to solve SBC with AI...")
            if solve_with_ai(driver):
                check_sbc_requirements(driver)
                submit_squad(driver)
                claim_rewards(driver)
            else:
                logging.error("AI failed to solve the SBC.")
            
            i += 1

# TODO: Move this to utilities after resolving TODOs.
def squad_builder_upgrade(driver, sort_type, quality):
    use_squad_builder(driver)
    # TODO: Don't sleep, wait for the necessary dropdown options 
    time.sleep(1)  # Allow dropdown options to become visible
    toggle_ignore_position(driver)

    # TODO: Wait for the animation to complete instead of sleeping
    time.sleep(.5) # Let the toggle complete the animation
    set_sorting_and_quality(driver, sort_type, quality)

    time.sleep(.5) # TODO: What are we sleeping for?

    helpers_build_squad(driver)
    time.sleep(2) # Allow requirements to update
    # TODO: This sleep duration is excessive. Is it even necessary?

    check_sbc_requirements(driver)
    submit_squad(driver)
    claim_rewards(driver)

def daily_gold_upgrade(driver, sort_type):
    navigate_to_sbc(driver)
    select_upgrades_menu(driver)
    sbc_completable = open_daily_upgrade(driver, "Daily Gold Upgrade")
    if sbc_completable > 0:
        for i in range(sbc_completable):
            time.sleep(1) # Allow the SBC an opportunity to load
            # Index 0 is locked out, so we let the first iteration be 5+1
            squad_success = build_squad_variable_rarity(driver, "Bronze", sort_type, False, 0, 6)
            if squad_success:
                # Index 1 through 5 are filled with bronze so set the limit to 6+5
                squad_success = build_squad_variable_rarity(driver, "Silver", sort_type, False, 0, 11)

            if squad_success:
                check_sbc_requirements(driver)
                submit_squad(driver)
                claim_rewards(driver)

            i += 1

def daily_challenges(driver: webdriver):
    retry_attempts = 0
    max_retry_attempts = 3

    while retry_attempts < max_retry_attempts:
        try:
            sort_type = "Lowest Quick Sell"
            for simple_upgrade_name in config.DAILY_SIMPLE_BRONZE_SBC_NAMES:
                daily_simple_upgrade(driver, simple_upgrade_name, sort_type, "Bronze")
            for simple_upgrade_name in config.DAILY_SIMPLE_SILVER_SBC_NAMES:
                daily_simple_upgrade(driver, simple_upgrade_name, sort_type, "Silver")
            daily_gold_upgrade(driver, sort_type)
            # If successful, break out of the loop
            break
        except selenium_exceptions.TimeoutException as e:
            take_screenshot(driver)
            logging.error(f"Timeout Exception occurred: {str(e)}")
        except Exception as e:
            take_screenshot(driver)
            logging.error(f"An error occurred: {str(e)}")

        # Increment the retry attempt count and wait before retrying
        retry_attempts += 1
        logging.info(f"Retrying... Attempt {retry_attempts}/{max_retry_attempts}")

        # Optional: Add a delay before the next retry (e.g., time.sleep(2))
    
    if retry_attempts == max_retry_attempts:
        logging.error("Maximum retry attempts reached. Terminating daily challenges.")

# TODO: IMPORTANT. The functions below need to be refactored to use existing helpers, or define new helpers.
def special_crafting_upgrade(driver, SBC_NAME, use_sbc_storage = False):
    #TODO: There is some duplicate code here. Consider refactoring into a common wrapper.
    retry_attempts = 0
    max_retry_attempts = 3
    while retry_attempts < max_retry_attempts:
        try:
            quality = "Gold"
            sort_type = "Lowest Quick Sell"
            navigate_to_sbc(driver)
            select_upgrades_menu(driver)
            sbc_completable = open_daily_upgrade(driver, SBC_NAME)
            if sbc_completable > 0:
                for i in range(sbc_completable):
                    sbc_completable = open_daily_upgrade(driver, SBC_NAME)
                    time.sleep(1)
                    if build_squad(driver, quality, rarity = None, sort_type = sort_type, use_sbc_storage = use_sbc_storage):
                        check_sbc_requirements(driver)

                        # TODO: This can be high risk, check the ratings of the cards added before clicking submit
                        submit_squad(driver)
                        claim_rewards(driver)
        except selenium_exceptions.TimeoutException as e:
            take_screenshot(driver)
            logging.error(f"Timeout Exception occurred: {str(e)}")
        except Exception as e:
            take_screenshot(driver)
            logging.error(f"An error occurred: {str(e)}")

        # Increment the retry attempt count and wait before retrying
        retry_attempts += 1
        logging.info(f"Retrying... Attempt {retry_attempts}/{max_retry_attempts}")
    
    # It actually already terminated the loop, but we should log the error
    if retry_attempts == max_retry_attempts:
        logging.error("Maximum retry attempts reached. Terminating special crafting upgrade.")

def build_squad(driver, quality, rarity, sort_type, use_sbc_storage = True):
    for index in range(0, 11):
        # Hide the popover if it's visible
        if sbc_requirements_popover_visible(driver):
            click_when_clickable(driver, By.CSS_SELECTOR, "div.ut-squad-summary-info")

         # If the slot is occupied, skip this interation and move onto the next index
        if is_slot_filled(driver, index) or is_slot_locked(driver, index):
            continue

        selected_position = select_position(driver, index=index)

        if selected_position:
            logging.info(f"Player selected at position: {selected_position}")
            time.sleep(1) # TODO: What to wait for instead?
            click_add_player_button(driver)
            time.sleep(.5)  # Allow dropdown options to become visible
            if use_sbc_storage:
                set_sbc_storage(driver)
            set_sorting_and_quality(driver, sort_type, quality)
            if rarity:
                set_rarity(driver, rarity)
            close_active_filter_by_position(driver, selected_position)
            click_search_button(driver)
            time.sleep(1)
            click_first_add_player(driver)
            time.sleep(.5)
        else:
            logging.error("Failed to add player.")
            return False
    
    return True

# Effectively the same as build_squad, but with the ability to specify how many rare players to add
# TODO: This could/should be the same method as above if I'm okay with sending a rare_count instead of specifying a rarity...
def build_squad_variable_rarity(driver, quality, sort_type, use_sbc_storage = True, rare_count = 0, limit = 0):
    current_rare_count = 0
    upper_range = 11 if limit == 0 else limit
    for index in range(0, upper_range):
        # Hide the popover if it's visible
        if sbc_requirements_popover_visible(driver):
            click_when_clickable(driver, By.CSS_SELECTOR, "div.ut-squad-summary-info")

         # If the slot is occupied, skip this interation and move onto the next index
        if is_slot_filled(driver, index) or is_slot_locked(driver, index):
            continue

        selected_position = select_position(driver, index=index)

        if selected_position:
            logging.info(f"Player selected at position: {selected_position}")
            time.sleep(1) # TODO: What to wait for instead?
            click_add_player_button(driver)
            time.sleep(.5)  # Allow dropdown options to become visible
            if use_sbc_storage:
                set_sbc_storage(driver)
            set_sorting_and_quality(driver, sort_type, quality)
            if (current_rare_count < rare_count):
                rarity = "Rare"
                current_rare_count += 1
            else:
                rarity = "Common"
            set_rarity(driver, rarity)
            close_active_filter_by_position(driver, selected_position)
            click_search_button(driver)
            time.sleep(1)
            click_first_add_player(driver)
            time.sleep(.5)
        else:
            logging.error("Failed to add player.")
            return False
    
    return True


def gold_upgrade(driver, repeats = 1, use_sbc_storage = True):
    challenge_name = "Gold Upgrade"
    logging.info(f"Starting {challenge_name} challenge.")

    try:
        quality = "Gold"
        sort_type = "Lowest Quick Sell"
        navigate_to_sbc(driver)
        select_upgrades_menu(driver)
        for i in range(repeats):
            open_daily_upgrade(driver, challenge_name)
            time.sleep(1)
            if build_squad(driver, quality, "Common", sort_type, use_sbc_storage):
                check_sbc_requirements(driver)

                # TODO: This can be high risk, check the ratings of the cards added before clicking submit
                submit_squad(driver)
                claim_rewards(driver)
    except selenium_exceptions.TimeoutException as e:
        take_screenshot(driver)
        logging.error(f"Timeout Exception occurred: {str(e)}")
    except Exception as e:
        take_screenshot(driver)
        logging.error(f"An error occurred: {str(e)}")

def solve_with_ai(driver):
    """
    Orchestrates the AI solving process:
    1. Scrape Requirements.
    2. Open Squad Builder > Search for players (fetching candidates).
    3. Call AI to pick players.
    4. Add chosen players to the squad.
    """
    try:
        # Step 1: Scrape Requirements
        logging.info("Scraping SBC requirements...")
        # Ensure the requirements are visible (sometimes hidden in a dropdown)
        if not sbc_requirements_popover_visible(driver):
             # Try to toggle it if not visible, or just assume it's in the DOM
             pass 
        
        requirements = get_sbc_requirements(driver)
        if not requirements:
            logging.warning("No requirements found. Proceeding blindly might fail.")

        # Step 2: Fetch Candidates
        # We need to act like we are adding a player to get the search results.
        # Strategy: Use Squad Builder to search for "Low to High" generally.
        logging.info("Opening Squad Builder to find candidates...")
        # Note: This is a simplification. Ideally, we should iterate through empty slots, 
        # but for now, let's try to fill the squad using the "Squad Builder" feature 
        # or by searching for players to add to the first empty slot.
        
        # Simpler approach: Go to add a player to the first slot, search, and scrape results.
        # This gives us a pool of players.
        
        # Find first empty slot
        slot_index = 0 
        while is_slot_filled(driver, slot_index) and slot_index < 11:
            slot_index += 1
            
        if slot_index >= 11:
            logging.info("Squad is already full.")
            return True

        select_position(driver, index=slot_index)
        time.sleep(1)
        click_add_player_button(driver)
        time.sleep(1)
        
        # Configure search (e.g., Gold Common Low to High to save costs)
        # We might want to make this configurable or dynamic based on requirements (later)
        set_sorting_and_quality(driver, sort="Lowest Quick Sell", quality="Gold") 
        click_search_button(driver)
        time.sleep(2) # Wait for results
        
        candidates = get_candidate_players(driver)
        if not candidates:
            logging.error("No candidate players found.")
            return False

        # Step 3: Ask AI
        logging.info(f"Asking AI to choose from {len(candidates)} candidates...")
        selected_indices = ai_client.solve_sbc(requirements, candidates)
        
        if not selected_indices:
            logging.warning("AI did not select any players.")
            return False

        # Step 4: Add Players
        # The candidates list has 'index' corresponding to the search result list.
        # We need to click "Add" on those specific items.
        # NOTE: Clicking "Add" adds them to the *currently selected slot* and then typically advances.
        # However, selecting multiple from a search result usually requires:
        # Click Item -> "Add to Squad" -> Item disappears/status changes.
        
        # Only simple addition logic for now: 
        # We are in the search view. We can add players by clicking them.
        # But we need to handle the indices correctly.
        
        logging.info(f"Adding players at indices: {selected_indices}")
        
        # We need to find the add buttons again because DOM might have shifted or we need fresh references
        results_list = wait_for_element(driver, By.CSS_SELECTOR, "ul.paginated-item-list.ut-pinned-list-container")
        items = results_list.find_elements(By.CSS_SELECTOR, "li.listFUTItem")
        
        for idx in selected_indices:
            if idx < len(items):
                item = items[idx]
                # Find the add button within this item
                try:
                    add_btn = item.find_element(By.CSS_SELECTOR, "button.btn-standard.call-to-action") 
                    # Note: Selector might need adjustment depending on exact UI state (e.g. "Add" vs "Swap")
                    driver.execute_script("arguments[0].scrollIntoView(true);", add_btn)
                    time.sleep(0.5)
                    add_btn.click()
                    time.sleep(0.5) # Wait for animation
                    logging.info(f"Added player at index {idx}")
                except Exception as e:
                    logging.error(f"Failed to add player at index {idx}: {e}")
        
        # Return to squad view
        # Usually there is a back button or we can click breadcrumbs
        # For now, let's assume we simply need to exit the search.
        # Using a generalized "Back" logic if available or re-navigating could work.
        # Assuming typical flow: After adding, we manually go back.
        
        # TODO: reliable way to return to squad view
        
        return True

    except Exception as e:
        logging.error(f"Error in solve_with_ai: {e}")
        return False

def special_upgrade(driver, challenge_name, repeats = 1, use_sbc_storage = True, rare_count = 1):
    logging.info(f"Starting {challenge_name} challenge.")

    try:
        quality = "Gold"
        sort_type = "Lowest Quick Sell"
        navigate_to_sbc(driver)
        select_upgrades_menu(driver)
        for i in range(repeats):
            open_daily_upgrade(driver, challenge_name)
            time.sleep(1)
            if build_squad_variable_rarity(driver, quality, sort_type, use_sbc_storage, rare_count):
                check_sbc_requirements(driver)

                # TODO: This can be high risk, check the ratings of the cards added before clicking submit
                submit_squad(driver)
                claim_rewards(driver)
    except selenium_exceptions.TimeoutException as e:
        take_screenshot(driver)
        logging.error(f"Timeout Exception occurred: {str(e)}")
    except Exception as e:
        take_screenshot(driver)
        logging.error(f"An error occurred: {str(e)}")