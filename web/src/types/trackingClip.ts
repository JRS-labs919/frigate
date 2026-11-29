export type TrackingClip = {
  /** day folder, YYYY-MM-DD */
  day: string;
  file: string;
  camera: string | null;
  subject: string | null;
  /** unix seconds */
  start_time: number | null;
  /** seconds */
  duration: number | null;
  /** bytes */
  size: number;
  thumbnail: boolean;
};
