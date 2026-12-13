import java.io.IOException;
import java.util.Locale;
import org.apache.hadoop.conf.Configuration;
import org.apache.hadoop.fs.Path;
import org.apache.hadoop.io.LongWritable;
import org.apache.hadoop.io.Text;
import org.apache.hadoop.mapreduce.Job;
import org.apache.hadoop.mapreduce.Mapper;
import org.apache.hadoop.mapreduce.Reducer;
import org.apache.hadoop.mapreduce.lib.input.FileInputFormat;
import org.apache.hadoop.mapreduce.lib.output.FileOutputFormat;

/**
 * JOB-2308: fiveg_share_daily
 * 分布式统计每日各区域（及全国 all）的 4G / 5G 流量构成与 5G 分流比（%）。
 *
 * 输入 CSV 列 (hdfs:///telco/ods/province_cdr/):
 *   0:date, 1:hour, 2:region, 3:province, 4:generation, 5:biz_type, 6:traffic_bytes, 7:users
 * 输出 TSV (hdfs:///telco/agg/fiveg/):
 *   date \t region \t total_bytes \t fiveg_bytes \t fiveg_share_pct
 */
public class FiveGShareDaily {

    public static class FiveGMapper extends Mapper<LongWritable, Text, Text, Text> {
        private final Text outKey = new Text();
        private final Text outVal = new Text();

        @Override
        protected void map(LongWritable key, Text value, Context context)
                throws IOException, InterruptedException {
            String line = value.toString().trim();
            if (line.isEmpty() || line.startsWith("date,")) {
                return;
            }
            String[] cols = line.split(",");
            if (cols.length < 8) {
                return;
            }
            String dt = cols[0];
            String region = cols[2];
            long bytes = Long.parseLong(cols[6]);
            long fiveg = "5G".equals(cols[4]) ? bytes : 0L;

            outVal.set(bytes + "," + fiveg);
            outKey.set(dt + "\t" + region);
            context.write(outKey, outVal);
            outKey.set(dt + "\tall");
            context.write(outKey, outVal);
        }
    }

    public static class FiveGCombiner extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long total = 0L;
            long fiveg = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                total += Long.parseLong(p[0]);
                fiveg += Long.parseLong(p[1]);
            }
            outVal.set(total + "," + fiveg);
            context.write(key, outVal);
        }
    }

    public static class FiveGReducer extends Reducer<Text, Text, Text, Text> {
        private final Text outVal = new Text();

        @Override
        protected void reduce(Text key, Iterable<Text> values, Context context)
                throws IOException, InterruptedException {
            long total = 0L;
            long fiveg = 0L;
            for (Text t : values) {
                String[] p = t.toString().split(",");
                total += Long.parseLong(p[0]);
                fiveg += Long.parseLong(p[1]);
            }
            double share = total > 0 ? (fiveg * 100.0 / total) : 0.0;
            outVal.set(String.format(Locale.US, "%d\t%d\t%.2f", total, fiveg, share));
            context.write(key, outVal);
        }
    }

    public static void main(String[] args) throws Exception {
        if (args.length < 2) {
            System.err.println("Usage: FiveGShareDaily <input_hdfs_path> <output_hdfs_path>");
            System.exit(1);
        }
        Configuration conf = new Configuration();
        Job job = Job.getInstance(conf, "JOB-2308:fiveg_share_daily");
        job.setJarByClass(FiveGShareDaily.class);
        job.setMapperClass(FiveGMapper.class);
        job.setCombinerClass(FiveGCombiner.class);
        job.setReducerClass(FiveGReducer.class);
        job.setOutputKeyClass(Text.class);
        job.setOutputValueClass(Text.class);

        FileInputFormat.addInputPath(job, new Path(args[0]));
        FileOutputFormat.setOutputPath(job, new Path(args[1]));
        System.exit(job.waitForCompletion(true) ? 0 : 1);
    }
}
