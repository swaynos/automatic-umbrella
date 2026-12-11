from selenium.webdriver.common.by import By
import logging

from utilities import wait_for_element

def get_sbc_requirements(driver):
    """
    Scrapes the SBC requirements from the current page.
    Assumes the requirements checklist is visible.
    """
    requirements = []
    try:
        # Wait for the requirements checklist to be present
        requirements_list = wait_for_element(driver, By.CSS_SELECTOR, "div.sbc-requirements-view ul.sbc-requirements-checklist")
        
        # Get all list items within the requirements checklist
        list_items = requirements_list.find_elements(By.TAG_NAME, "li")
        
        for item in list_items:
            # Parse the text of the requirement
            requirements.append(item.text.strip())
            
        logging.info(f"Scraped {len(requirements)} requirement(s): {requirements}")
    except Exception as e:
        logging.error(f"Error scraping SBC requirements: {str(e)}")
        
    return requirements

def parse_player_card(card_element):
    """
    Parses a single player card element to extract details.
    """
    try:
        # Assuming typical FUT Web App card structure. 
        # This will need precise CSS selectors based on the current DOM.
        
        # Rating
        rating_elem = card_element.find_element(By.CSS_SELECTOR, ".rating")
        rating = int(rating_elem.text.strip())
        
        # Name
        name_elem = card_element.find_element(By.CSS_SELECTOR, ".name")
        name = name_elem.text.strip()
        
        # Position
        pos_elem = card_element.find_element(By.CSS_SELECTOR, ".position")
        position = pos_elem.text.strip()
        
        # Check for rarity classes or styles
        classes = card_element.get_attribute("class")
        rarity = "Common" # Default
        if "rare" in classes or "gold-rare" in classes or "special" in classes: # Simplified heuristic
             rarity = "Rare"
        
        return {
            "name": name,
            "rating": rating,
            "position": position,
            "rarity": rarity
        }
    except Exception as e:
        logging.warning(f"Failed to parse player card: {e}")
        return None

def get_candidate_players(driver):
    """
    Scrapes the list of players currently visible in search results.
    """
    candidates = []
    try:
        # Wait for the results list
        results_list = wait_for_element(driver, By.CSS_SELECTOR, "ul.paginated-item-list.ut-pinned-list-container")
        
        # Find all list items
        items = results_list.find_elements(By.CSS_SELECTOR, "li.listFUTItem")
        
        logging.info(f"Found {len(items)} player items in search results.")
        
        for i, item in enumerate(items):
             player_data = parse_player_card(item)
             if player_data:
                 player_data["index"] = i # Store the index to click it later
                 candidates.append(player_data)
                 
    except Exception as e:
        logging.error(f"Error getting candidate players: {str(e)}")
        
    return candidates
