// Sample sites for /dev/spotlight: made up, but every figure on the page is counted from these rows, so they agree.
export const STAGES = ["Site check", "Approval", "Agreement", "Fit-out", "Opened"] as const;
export const FORMATS = ["High street", "Mall", "Office park", "Transit"] as const;
const TARGET: Record<string, number> = { "Site check": 14, Approval: 10, Agreement: 30, "Fit-out": 45 };
const DESKS = ["Finance", "Legal", "Finance", "Design", "Operations"];

export type Site = { code: string; name: string; city: string; format: string; stage: string; days: number | null; overdue: boolean; rent: number; desk: string };

/** The usual rent per sq ft, then the places. */
const CITIES: [city: string, rent: number, places: string][] = [
  ["Bengaluru", 212, "Indiranagar|Koramangala|HSR Layout|Whitefield|Jayanagar|MG Road|Church Street|Bellandur|Marathahalli|Electronic City|Hebbal|Yelahanka|Malleshwaram|Rajajinagar|JP Nagar|Banashankari|Sarjapur Road|BTM Layout|Brookefield|Kalyan Nagar|Kammanahalli|Frazer Town|Sadashivanagar|Domlur|Richmond Road|Basavanagudi|Manyata Tech Park"],
  ["Mumbai", 383, "Bandra West|Andheri West|Andheri East|Lower Parel|Powai|Juhu|Colaba|Fort|Worli|Dadar|Malad West|Goregaon East|Borivali West|Kandivali East|Ghatkopar|Chembur|Vile Parle|Santacruz West|Khar West|BKC|Mulund West|Versova|Matunga|Kala Ghoda"],
  ["Pune", 164, "Koregaon Park|Baner|Aundh|Viman Nagar|Kalyani Nagar|Hinjewadi|Wakad|Kothrud|FC Road|JM Road|Camp|Magarpatta|Hadapsar|Kharadi|Balewadi|Pimple Saudagar|Bavdhan|NIBM Road|Deccan"],
  ["Gurugram", 246, "Cyber Hub|Golf Course Road|Sector 29|MG Road|Sohna Road|Galleria Market|Sector 14|Sector 56|Udyog Vihar|Golf Course Extension|Sector 82|Palam Vihar|South City|Sushant Lok|Sector 49|Dwarka Expressway|Sector 31"],
  ["Delhi", 312, "Connaught Place|Khan Market|Hauz Khas|Saket|Greater Kailash|Rajouri Garden|Karol Bagh|Lajpat Nagar|Vasant Kunj|Dwarka|Rohini|Nehru Place|Punjabi Bagh"],
  ["Noida", 156, "Sector 18|Sector 62|Sector 50|Sector 104|Sector 137|Sector 76|Film City|Sector 15|Sector 128|Sector 44"],
  ["Ahmedabad", 118, "SG Highway|CG Road|Prahlad Nagar|Bodakdev|Satellite|Vastrapur|Navrangpura|Thaltej|Science City"],
  ["Hyderabad", 161, "Banjara Hills|Jubilee Hills|HITEC City|Gachibowli|Kondapur|Madhapur|Begumpet"],
  ["Ghaziabad", 108, "Indirapuram|Vaishali|Raj Nagar Extension|Kaushambi|Vasundhara|Crossings Republik"],
  ["Lucknow", 94, "Hazratganj|Gomti Nagar|Aliganj|Indira Nagar"],
  ["Navi Mumbai", 188, "Vashi|Belapur|Kharghar"],
];

export const SITES: Site[] = CITIES.flatMap(([city, usual, places], c) => {
  const names = places.split("|");
  const opened = Math.round(names.length * 0.1);
  return names.map((name, i) => {
    const turn = (i * 7 + c * 3) % 10;
    const stage = i < opened ? "Opened" : turn < 3 ? "Site check" : turn < 5 ? "Approval" : turn < 7 ? "Agreement" : "Fit-out";
    const target = TARGET[stage];
    const used = ((i * 37 + c * 17) % 100) / 84;
    return {
      code: `SL-${String((c + 1) * 100 + i + 1).padStart(4, "0")}`,
      name,
      city,
      format: FORMATS[(i * 3 + c) % 7 % 4] ?? "Mall",
      stage,
      days: target ? Math.max(Math.round(target * used), 1) : null,
      overdue: !!target && Math.round(target * used) > target,
      rent: Math.round(usual * (0.84 + ((i * 29 + 11) % 33) / 100)),
      desk: DESKS[(i + c) % DESKS.length] ?? "Finance",
    };
  });
});
