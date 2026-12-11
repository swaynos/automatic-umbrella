import logging
import json
from openai import OpenAI
import config

class AIClient:
    def __init__(self):
        self.api_key = config.OPENAI_API_KEY
        if not self.api_key:
            logging.warning("OPENAI_API_KEY is not set. AI features will not work.")
            self.client = None
        else:
            self.client = OpenAI(api_key=self.api_key)
        self.model = config.OPENAI_MODEL

    def solve_sbc(self, requirements: list[str], candidates: list[dict]) -> list[int]:
        """
        Analyzes SBC requirements and a list of candidate players to determine the optimal squad.

        Args:
            requirements: A list of strings describing the SBC requirements (e.g., ["Min. Team Rating: 82", "Min. 1 Player from Premier League"]).
            candidates: A list of dictionaries representing available players. Each dictionary should contain keys like 'name', 'rating', 'position', 'rarity', 'cost', and 'index'.

        Returns:
            A list of integers representing the 'index' of the selected players from the candidates list. 
            Returns an empty list if no solution is found or an error occurs.
        """
        if not self.client:
            logging.error("AIClient is not initialized. Cannot solve SBC.")
            return []

        prompt = f"""
        You are an expert at solving EA FC 25 Squad Building Challenges (SBCs).
        
        Task: Select a list of players from the provided candidates that satisfy ALL the given requirements.
        Goal: Minimize the total cost (or value) of the players used. Prefer using lower-rated or common items if they satisfy the requirements.
        
        Requirements:
        {json.dumps(requirements, indent=2)}
        
        Candidates (List of available players):
        {json.dumps(candidates, indent=2)}
        
        Return ONLY a JSON object with a single key "selected_player_indices" containing a list of the 'index' values of the chosen players.
        Example: {{ "selected_player_indices": [0, 4, 12] }}
        """

        try:
            response = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "You are a helpful assistant that acts as an SBC solver engine. You output valid JSON only."},
                    {"role": "user", "content": prompt}
                ],
                response_format={ "type": "json_object" }
            )
            
            content = response.choices[0].message.content
            if not content:
                 logging.error("Received empty response from OpenAI.")
                 return []

            result = json.loads(content)
            selected_indices = result.get("selected_player_indices", [])
            
            logging.info(f"AI selected {len(selected_indices)} players for the SBC.")
            return selected_indices

        except Exception as e:
            logging.error(f"Error calling OpenAI API: {e}")
            return []
