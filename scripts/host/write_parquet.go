// write_parquet converts a CSV of ts,direction,len,ue_ip rows into the Parquet
// layout the UPF pseudo driver replays. Run it in go-upf, which has the dependency.
package main

import (
	"encoding/csv"
	"fmt"
	"os"
	"strconv"

	"github.com/parquet-go/parquet-go"
)

type row struct {
	Timestamp float64 `parquet:"ts"`
	Direction string  `parquet:"direction"`
	Length    int64   `parquet:"len"`
	Action    string  `parquet:"action"`
	UEIP      string  `parquet:"ue_ip"`
}

func convert(input, output string) error {
	file, err := os.Open(input)
	if err != nil {
		return err
	}
	defer file.Close()
	records, err := csv.NewReader(file).ReadAll()
	if err != nil {
		return err
	}
	rows := make([]row, 0, len(records))
	for _, record := range records {
		if len(record) != 4 {
			return fmt.Errorf("expected ts,direction,len,ue_ip, got %v", record)
		}
		timestamp, err := strconv.ParseFloat(record[0], 64)
		if err != nil {
			return err
		}
		length, err := strconv.ParseInt(record[2], 10, 64)
		if err != nil {
			return err
		}
		rows = append(rows, row{
			Timestamp: timestamp,
			Direction: record[1],
			Length:    length,
			Action:    "allow",
			UEIP:      record[3],
		})
	}
	return parquet.WriteFile(output, rows)
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: write_parquet <input.csv> <output.parquet>")
		os.Exit(2)
	}
	if err := convert(os.Args[1], os.Args[2]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
