// What each look is for, in the owner console's look picker (S3-38). Kept out of theme.ts so the
// client app, which never shows it, doesn't ship it.

/** One line per preset key; a key without one shows no description. */
export const PRESET_DESCRIPTIONS: Record<string, string> = {
  quartz: "Cool slate neutrals and 10 px corners: the Z-Matrix default.",
  warm: "Stone neutrals, a copper accent and softer 14 px corners.",
  espresso: "Dark roast neutrals, a caramel accent, Fraunces titles over a fine grid: for cafés and QSR.",
  linen: "Warm paper, a terracotta accent and Fraunces titles on a grain: Espresso's light twin, for lifestyle retail.",
  midnight: "Deep navy, a teal accent and Space Grotesk titles on glass panels over a soft glow: for logistics and tech.",
  forest: "Deep green neutrals, a brass accent and Playfair Display titles on a grain: for hospitality and premium brands.",
  saffron: "Cream neutrals, a saffron accent and Figtree titles over a dot pattern: for Indian retail, QSR and festive brands.",
  graphite: "Crisp zinc neutrals, an electric blue accent, Inter titles and compact spacing: for corporate and finance.",
  sage: "Soft green-grey neutrals, a green accent and Manrope titles on a grain: for healthcare and wellness.",
  plum_noir: "Near-black plum, an orchid accent and DM Serif Display titles on glass over a glow: for fashion and beauty.",
  harbor: "Cool harbour greys, an ocean blue accent and layered panels: for real estate and logistics.",
  rose: "Blush neutrals, a rose accent and Instrument Serif titles with round 16 px corners: for beauty and lifestyle.",
  black_gold: "A near-black navy menu with gold highlights and a navy accent on layered panels: the most premium look, for luxury and jewellery.",
  midnight_sky: "A royal blue menu with yellow highlights and an ocean accent: the strongest brand feel, for electronics and telecom.",
  orange_sunset: "A slate menu with orange highlights, Inter titles and compact spacing: serious with some warmth, for corporate retail.",
  summer: "A deep sea menu with orange highlights, a cyan accent and Figtree titles: the liveliest look, for food, QSR and retail.",
  harmony: "A black menu with soft yellow highlights and a charcoal accent on off-white: modern and minimal.",
  minty: "A navy menu with sage highlights on a pale green page, Manrope titles on a grain: calm, for healthcare and wellness.",
  earthy_tones: "A charcoal menu with taupe highlights and Fraunces titles on layered panels and a grain: for home and furniture.",
};
